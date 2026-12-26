"""
小助手通知機器人（跟 TradingView「🤖小助手 v7」同一套規則）
每 15 分鐘執行一次：抓 15 分 K 和 4 小時 K → 照小助手規則重跑 → 有新的訊號就推播到 ntfy。

通知格式：幣種｜價格｜多空｜時間
"""
import json, os, sys, time, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta

# ── 設定（跟小助手 v7 預設一樣）──
SYMBOLS   = [s.strip() for s in os.getenv("SYMBOLS", "ETH,SOL").split(",") if s.strip()]
NTFY      = os.getenv("NTFY_TOPIC", "")          # ntfy 頻道名稱（GitHub Secrets）
GMAIL_USER = os.getenv("GMAIL_USER", "")         # 寄件的 Gmail 地址（GitHub Secrets）
GMAIL_PASS = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")  # Gmail「應用程式密碼」16 碼
MAIL_TO    = os.getenv("MAIL_TO", "")            # 收件地址，不填就寄給自己
RISK_U    = float(os.getenv("RISK_U", "2"))      # 每張最多賠幾 U
SEND_PREP = os.getenv("SEND_PREP", "0") == "1"   # 設成 1：4 燈全亮時也先通知「準備」
TP_R, MIN_ATR, MAX_BARS, NEAR_PCT, FEE_PCT = 1.5, 2.0, 8, 0.05, 0.07
MID_PCT, LOW_PCT = 0.6, 0.3
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
TW = timezone(timedelta(hours=8))
UA = {"User-Agent": "xiaozhushou-bot/1.0"}


# ── 抓資料：先 BingX，抓不到再用 Kraken ──
def http_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())

def bingx(sym, interval, limit):
    q = urllib.parse.urlencode({"symbol": f"{sym}-USDT", "interval": interval, "limit": limit})
    for path in ("/openApi/swap/v3/quote/klines", "/openApi/swap/v2/quote/klines"):
        try:
            j = http_json("https://open-api.bingx.com" + path + "?" + q)
            if j.get("code") == 0 and j.get("data"):
                rows = [(int(k["time"]), float(k["open"]), float(k["high"]), float(k["low"]), float(k["close"]), float(k["volume"])) for k in j["data"]]
                return sorted(rows)
        except Exception as e:
            print("bingx", path, e, file=sys.stderr)
    return None

KRAKEN = {"ETH": "XETHZUSD", "SOL": "SOLUSD", "BTC": "XXBTZUSD", "LINK": "LINKUSD", "XRP": "XXRPZUSD", "DOGE": "XDGUSD"}
def kraken(sym, minutes):
    pair = KRAKEN.get(sym, sym + "USD")
    try:
        j = http_json(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval={minutes}")
        if j.get("error"):
            print("kraken", j["error"], file=sys.stderr); return None
        data = next(v for k, v in j["result"].items() if k != "last")
        return [(int(r[0]) * 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6])) for r in data]
    except Exception as e:
        print("kraken", e, file=sys.stderr); return None

def get_bars(sym):
    m15 = bingx(sym, "15m", 1000); h4 = bingx(sym, "4h", 500); src = "BingX"
    if not m15 or not h4:
        m15 = kraken(sym, 15); h4 = kraken(sym, 240); src = "Kraken"
    return m15, h4, src


# ── 指標（跟 Pine 一樣的算法）──
def ema(x, n):
    a = 2 / (n + 1); out = [x[0]]
    for v in x[1:]:
        out.append(a * v + (1 - a) * out[-1])
    return out

def rma(x, n):
    a = 1 / n; out = [x[0]]
    for v in x[1:]:
        out.append(a * v + (1 - a) * out[-1])
    return out

def rsi(c, n=14):
    up = [0.0] + [max(c[i] - c[i-1], 0) for i in range(1, len(c))]
    dn = [0.0] + [max(c[i-1] - c[i], 0) for i in range(1, len(c))]
    u, d = rma(up, n), rma(dn, n)
    return [100 - 100 / (1 + (u[i] / d[i] if d[i] else 1e12)) for i in range(len(c))]

def atr(h, l, c, n=14):
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i-1]), abs(l[i] - c[i-1])) for i in range(1, len(c))]
    return rma(tr, n)

def supertrend_dir(h, l, c, f=3.0, p=10):
    a = atr(h, l, c, p); n = len(c)
    up = [(h[i] + l[i]) / 2 - f * a[i] for i in range(n)]
    dn = [(h[i] + l[i]) / 2 + f * a[i] for i in range(n)]
    U, D, d = up[:], dn[:], [1] * n
    for i in range(1, n):
        U[i] = up[i] if up[i] > U[i-1] or c[i-1] < U[i-1] else U[i-1]
        D[i] = dn[i] if dn[i] < D[i-1] or c[i-1] > D[i-1] else D[i-1]
        d[i] = (-1 if c[i] > D[i-1] else 1) if d[i-1] == 1 else (1 if c[i] < U[i-1] else -1)
    return d  # -1 = 向上

def lights(h, l, c):
    a, b, r = ema(c, 144), ema(c, 169), rsi(c)
    m = [x - y for x, y in zip(ema(c, 12), ema(c, 26))]
    sig = ema(m, 9); sd = supertrend_dir(h, l, c)
    bu, be = [], []
    for i in range(len(c)):
        hist = m[i] - sig[i]
        bu.append(int(c[i] > max(a[i], b[i])) + int(r[i] > 50) + int(hist > 0) + int(sd[i] < 0))
        be.append(int(c[i] < min(a[i], b[i])) + int(r[i] < 50) + int(hist < 0) + int(sd[i] > 0))
    return bu, be


# ── 照小助手規則重跑，找出所有事件 ──
def run(m15, h4):
    t = [r[0] for r in m15]; o = [r[1] for r in m15]; h = [r[2] for r in m15]
    l = [r[3] for r in m15]; c = [r[4] for r in m15]; v = [r[5] for r in m15]
    n = len(c)
    bull, bear = lights(h, l, c)
    A = atr(h, l, c)
    # 4 小時燈號：只用已經收完的 4 小時 K
    H4 = 4 * 3600 * 1000
    hb, hr = lights([r[2] for r in h4], [r[3] for r in h4], [r[4] for r in h4])
    h4close = [r[0] + H4 for r in h4]
    # VWAP（每天 UTC 00:00 重算，等於台灣 08:00）
    vw, day, spv, sv = [], None, 0.0, 0.0
    for i in range(n):
        dd = t[i] // 86400000
        if dd != day:
            day, spv, sv = dd, 0.0, 0.0
        tp = (h[i] + l[i] + c[i]) / 3
        spv += tp * v[i]; sv += v[i]
        vw.append(spv / sv if sv else c[i])

    events = []
    j = -1; pos = None
    prev_full = (False, False)
    for i in range(200, n):
        close_t = t[i] + 15 * 60 * 1000
        while j + 1 < len(h4close) and h4close[j + 1] <= close_t:
            j += 1
        hd = 0 if j < 0 else (1 if hb[j] >= 3 else -1 if hr[j] >= 3 else 0)
        d = 1 if bull[i] >= 4 else -1 if bear[i] >= 4 else 0
        done = False
        # 管理持倉
        if pos and i > pos["bar"]:
            if (l[i] <= pos["sl"]) if pos["dir"] == 1 else (h[i] >= pos["sl"]):
                why = "保本出場" if pos["be"] else "止損"; px = pos["sl"]; done = True
            elif (h[i] >= pos["tp"]) if pos["dir"] == 1 else (l[i] <= pos["tp"]):
                why = "止盈 🎉"; px = pos["tp"]; done = True
            else:
                if not pos["be"] and ((h[i] >= pos["bep"]) if pos["dir"] == 1 else (l[i] <= pos["bep"])):
                    pos["be"] = True; pos["sl"] = pos["ent"]
                    events.append((close_t, "be", pos["dir"], pos["ent"], pos))
                if (pos["dir"] == 1 and bear[i] >= 3) or (pos["dir"] == -1 and bull[i] >= 3):
                    why = "燈號反轉，平倉"; px = c[i]; done = True
                elif i - pos["bar"] >= MAX_BARS:
                    why = "時間到，平倉"; px = c[i]; done = True
            if done:
                r = (px - pos["ent"]) * pos["dir"] / pos["risk"]
                u = r * pos["ru"] - pos["qty"] * pos["ent"] * FEE_PCT / 100
                events.append((close_t, "exit", pos["dir"], px, {"why": why, "u": u}))
                pos = None
        # 新進場
        if pos is None and not done and d != 0:
            blocked = hd != d
            tol = vw[i] * NEAR_PCT / 100
            if not blocked:
                setup = (c[i] > vw[i] and l[i] <= vw[i] + tol and c[i] >= o[i]) if d == 1 else \
                        (c[i] < vw[i] and h[i] >= vw[i] - tol and c[i] <= o[i])
                if setup:
                    risk = max(c[i] - (l[i] - A[i] * .25), A[i] * MIN_ATR) if d == 1 else max((h[i] + A[i] * .25) - c[i], A[i] * MIN_ATR)
                    ru = RISK_U  # 4 燈全亮 + 大方向同向 = 信心高 = 滿注
                    pos = {"dir": d, "ent": c[i], "risk": risk, "sl": c[i] - d * risk, "tp": c[i] + d * risk * TP_R,
                           "bep": c[i] + d * risk, "ru": ru, "qty": ru / (risk + c[i] * FEE_PCT / 100), "bar": i, "be": False}
                    events.append((close_t, "entry", d, c[i], dict(pos)))
        # 4 燈全亮（大方向同向）剛出現
        fl, fs = bull[i] == 4 and hd == 1, bear[i] == 4 and hd == -1
        if pos is None and not done:
            if fl and not prev_full[0]:
                events.append((close_t, "prep", 1, c[i], {"vw": vw[i]}))
            if fs and not prev_full[1]:
                events.append((close_t, "prep", -1, c[i], {"vw": vw[i]}))
        prev_full = (fl, fs)
    return events


def fp(x):
    return f"{x:,.4f}" if x < 10 else f"{x:,.2f}"

def text(sym, ev):
    t, kind, d, px, info = ev
    tm = datetime.fromtimestamp(t / 1000, TW).strftime("%m/%d %H:%M")
    side = "做多 📈" if d == 1 else "做空 📉"
    if kind == "entry":
        return (f"🤖 {sym}｜{fp(px)}｜{side}｜{tm}",
                f"止損 {fp(info['sl'])}｜止盈 {fp(info['tp'])}｜{info['qty']:.2f} 顆\n到 {fp(info['bep'])} 時止損移到進場價", "high")
    if kind == "be":
        return (f"🤖 {sym}｜{fp(px)}｜🛡 止損移到進場價｜{tm}", f"把 BingX 的止損改成 {fp(px)}", "default")
    if kind == "exit":
        return (f"🤖 {sym}｜{fp(px)}｜🏁 {info['why']}｜{tm}", f"這張約 {info['u']:+.2f} U（已扣手續費）", "default")
    return (f"🔔 {sym}｜{fp(px)}｜準備{'做多' if d == 1 else '做空'}｜{tm}",
            f"4 燈全亮，等回到藍線 {fp(info['vw'])} 出現 ✅ 再下", "low")

def push(title, body, prio):
    sent = False
    if NTFY:
        import base64
        req = urllib.request.Request("https://ntfy.sh/" + NTFY, data=body.encode(), method="POST",
                                     headers={"Title": "=?UTF-8?B?" + base64.b64encode(title.encode()).decode() + "?=",
                                              "Priority": prio, **UA})
        urllib.request.urlopen(req, timeout=20).read(); sent = True
    if GMAIL_USER and GMAIL_PASS:
        import smtplib
        from email.mime.text import MIMEText
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = title; msg["From"] = GMAIL_USER; msg["To"] = MAIL_TO or GMAIL_USER
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
            smtp.login(GMAIL_USER, GMAIL_PASS)
            smtp.send_message(msg)
        sent = True
    if not sent:
        print("[沒有設定 NTFY_TOPIC 或 GMAIL，只印出來]", title, body)


def main():
    state = {}
    if os.path.exists(STATE_FILE):
        state = json.load(open(STATE_FILE))
    now = int(time.time() * 1000)
    changed = False
    for sym in SYMBOLS:
        m15, h4, src = get_bars(sym)
        if not m15 or not h4 or len(m15) < 300:
            print(sym, "抓不到資料"); continue
        # 只用已經收完的 K 棒
        m15 = [r for r in m15 if r[0] + 15 * 60 * 1000 <= now]
        h4 = [r for r in h4 if r[0] + 4 * 3600 * 1000 <= now]
        evs = run(m15, h4)
        last = state.get(sym, now - 45 * 60 * 1000)   # 第一次跑：只看最近 45 分鐘
        new = [e for e in evs if e[0] > last and (SEND_PREP or e[1] != "prep")]
        print(sym, src, "bars", len(m15), "events", len(evs), "new", len(new))
        for e in new:
            title, body, prio = text(sym, e)
            push(title, body, prio); print("  →", title, "|", body.replace("\n", " / "))
        if evs:
            newest = max(e[0] for e in evs)
            if newest > state.get(sym, 0):
                state[sym] = max(newest, last); changed = True
    if changed:
        json.dump(state, open(STATE_FILE, "w"), indent=1)

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        push("🤖 測試｜小助手通知機器人｜已連線", "收到這則就代表設定成功了 🎉", "default")
    else:
        main()
