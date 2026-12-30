#!/usr/bin/env python3
"""Fetch Taiwan after-hours market data and rewrite data.json.

Sources (all public, no API key):
- TWSE / TPEx official after-hours endpoints for rankings
  (volume, amount, limit up/down, institutional, margin).
- Yahoo Finance chart/search for watchlist quotes, K-line history, news.

Each section is updated independently: if a source fails or has not
published yet, the previous section data is kept with its original date.
Only the Python standard library is used, so GitHub Actions needs no
pip install step.
"""
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_PATH = os.path.join(HERE, "data.json")
GOOAYE_PATH = os.path.join(HERE, "gooaye.json")
SEARCH_PATH = os.path.join(HERE, "search.json")
CHIPS_PATH = os.path.join(HERE, "chips.json")
COMPARE_PATH = os.path.join(HERE, "compare.json")
NSF_PATH = os.path.join(HERE, "nsf.json")
TPE = timezone(timedelta(hours=8))
HIST_BARS = 300  # ~14 months: 1-year view (240) + MA240 年線 headroom
MONTHLY_BARS = 60  # ~5 years of monthly bars for 月K (separate from daily)
WEEKLY_BARS = 156  # ~3 years of weekly bars for 週K (separate from daily)
COST_BARS = 150  # cost-line estimate window (近6個月), aligned to bars tail
UA = {"User-Agent": "Mozilla/5.0 (compatible; taiwan-stock-site/1.0)"}

INST_MAP = {}
_CHART_CACHE = {}
_MINUTE_CACHE = {}
MARGIN_MAP = {}
TWSE_MARKET_RAW = {}  # date_compact -> {taiex, amountYi} from MI_INDEX
TWSE_MARGIN_AMT = {}  # date_compact -> 融資金額增減（億） from MI_MARGN summary

WATCHLIST = [
    ("^TWII", "加權指數", "大盤", "index"),
    ("0050.TW", "元大台灣50", "0050", "stock"),
    ("2330.TW", "台積電", "2330", "stock"),
    ("2327.TW", "國巨", "2327", "stock"),
    ("2313.TW", "華通", "2313", "stock"),
    ("2344.TW", "華邦電", "2344", "stock"),
    ("1802.TW", "台玻", "1802", "stock"),
    ("1815.TWO", "富喬", "1815", "stock"),
    ("3105.TWO", "穩懋", "3105", "stock"),
    ("2303.TW", "聯電", "2303", "stock"),
    ("2884.TW", "玉山金", "2884", "stock"),
]


_HOST_FAILS = {}
_HOST_LOCK = threading.Lock()


def fetch_json(url, timeout=12, attempts=2):
    # Fail fast: a slow source must not hold the whole batch hostage.
    # 12s x 2 attempts caps one URL at ~25s (was 30s x 3 + sleeps
    # ~= 96s). A per-host circuit breaker skips a host that just
    # failed twice for 90s, so e.g. a TPEx outage costs two timeouts
    # total instead of one per date/stock. Callers already keep the
    # previous section data when a fetch raises.
    host = urllib.parse.urlparse(url).netloc
    with _HOST_LOCK:
        fails, until = _HOST_FAILS.get(host, (0, 0))
    if fails >= 2 and time.time() < until:
        raise TimeoutError(f"{host} circuit open, skipping")
    last = None
    for attempt in range(attempts):
        try:
            headers = dict(UA, **{"Accept-Encoding": "gzip"})
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    body = gzip.decompress(body)
                out = json.loads(body.decode("utf-8", "replace"))
            with _HOST_LOCK:
                _HOST_FAILS.pop(host, None)
            return out
        except Exception as e:
            last = e
            if attempt + 1 < attempts:
                time.sleep(1)
    with _HOST_LOCK:
        fails, _ = _HOST_FAILS.get(host, (0, 0))
        _HOST_FAILS[host] = (fails + 1, time.time() + 90)
    raise last


def num(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "---", "X", "除權息"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def roc_to_iso(s):
    """'1151211' or '115/12/11' -> '2026-12-11'."""
    s = str(s).replace("/", "").replace("年", "").replace("月", "") \
        .replace("日", "").strip()
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"
    return None


def is_common_stock(code):
    """Listed/OTC common stock: 4-digit code, not ETF (00xx) / warrant."""
    return len(code) == 4 and code.isdigit() and not code.startswith("00")


# ---------------------------------------------------------------- TWSE/TPEx
def twse_daily(date):
    """All listed stocks daily quotes for a date (YYYYMMDD)."""
    url = ("https://www.twse.com.tw/exchangeReport/MI_INDEX"
           f"?response=json&date={date}&type=ALLBUT0999")
    d = fetch_json(url)
    if d.get("stat") != "OK":
        return None, []
    rows = []
    for table in d.get("tables", []):
        fields = table.get("fields") or []
        if fields[:2] == ["指數", "收盤指數"]:
            for r in table.get("data", []):
                if str(r[0]).strip() == "發行量加權股價指數":
                    chg = num(r[3])
                    if chg is not None and "-" in str(r[2]):
                        chg = -abs(chg)
                    TWSE_MARKET_RAW.setdefault(date, {})["taiex"] = {
                        "value": num(r[1]), "change": chg,
                        "changePct": num(r[4])}
        if fields and fields[0] == "成交統計":
            for r in table.get("data", []):
                if str(r[0]).startswith("總計"):
                    amt = num(r[1])
                    if amt is not None:
                        TWSE_MARKET_RAW.setdefault(date, {})["amountYi"] = \
                            round(amt / 1e8, 2)
        if "證券代號" not in fields or "收盤價" not in fields:
            continue
        idx = {f: i for i, f in enumerate(fields)}
        for r in table.get("data", []):
            code = str(r[idx["證券代號"]]).strip()
            close = num(r[idx["收盤價"]])
            if close is None:
                continue
            sign = str(r[idx.get("漲跌(+/-)", -1)]) if "漲跌(+/-)" in idx else ""
            diff = num(r[idx["漲跌價差"]]) if "漲跌價差" in idx else None
            if diff is not None and "-" in sign:
                diff = -abs(diff)
            rows.append({
                "code": code,
                "name": str(r[idx["證券名稱"]]).strip().rstrip("*"),
                "market": "上市",
                "open": num(r[idx["開盤價"]]) if "開盤價" in idx else None,
                "high": num(r[idx["最高價"]]) if "最高價" in idx else None,
                "low": num(r[idx["最低價"]]) if "最低價" in idx else None,
                "close": close,
                "change": diff,
                "volumeLots": (num(r[idx["成交股數"]]) or 0) / 1000
                if "成交股數" in idx else None,
                "amountYi": (num(r[idx["成交金額"]]) or 0) / 1e8
                if "成交金額" in idx else None,
            })
    iso = f"{date[:4]}-{date[4:6]}-{date[6:8]}"
    return roc_to_iso(d.get("date", "")) or iso, rows


def tpex_daily(date_iso):
    """OTC daily quotes. TPEx openapi returns the latest trading day."""
    url = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
    data = fetch_json(url)
    rows = []
    day = None
    for r in data:
        code = str(r.get("SecuritiesCompanyCode", "")).strip()
        close = num(r.get("Close"))
        if close is None or not code:
            continue
        day = roc_to_iso(r.get("Date", "")) or day
        diff = num(r.get("Change"))
        rows.append({
            "code": code,
            "name": str(r.get("CompanyName", "")).strip().rstrip("*"),
            "market": "上櫃",
            "open": num(r.get("Open")),
            "high": num(r.get("High")),
            "low": num(r.get("Low")),
            "close": close,
            "change": diff,
            "volumeLots": (num(r.get("TradingShares")) or 0) / 1000,
            "amountYi": (num(r.get("TransactionAmount")) or 0) / 1e8,
        })
    return day, rows


def tick(price):
    if price < 10: return 0.01
    if price < 50: return 0.05
    if price < 100: return 0.1
    if price < 500: return 0.5
    if price < 1000: return 1.0
    return 5.0


def limit_prices(prev):
    t = tick(prev)
    up = math.floor(prev * 1.10 / t + 1e-9) * t
    dn = math.ceil(prev * 0.90 / t - 1e-9) * t
    return round(up, 2), round(dn, 2)


def enrich(rows):
    for r in rows:
        prev = None
        if r["change"] is not None:
            prev = r["close"] - r["change"]
        r["prevClose"] = prev
        r["changePct"] = (r["change"] / prev * 100) if prev else None
        # Exact limit determination (official rule): close equals the
        # day's limit price = reference price +/-10% rounded to tick
        # (down for limit-up, up for limit-down). prevClose here is
        # close-change, i.e. the reference price incl. ex-div days.
        # Never inferred from changePct proximity.
        r["isLimitUp"] = r["isLimitDown"] = False
        if prev:
            up, dn = limit_prices(prev)
            r["isLimitUp"] = abs(r["close"] - up) < 0.011
            r["isLimitDown"] = abs(r["close"] - dn) < 0.011
    return rows


def apply_official_quote(entry, row, date):
    """Override Yahoo-derived quote fields with the official TWSE/TPEx
    daily row for the same date.

    Watchlist/detail changePct is normally computed from Yahoo bars
    (last close vs bars[-2] close). If Yahoo drops or garbles the
    previous trading day's bar, bars[-2] silently becomes an earlier
    day and the % is wrong (0050 2026-12-18 showed +4.05% vs the
    12-16 close instead of +0.06% vs 12-17). The official row's
    close/change already encodes the true reference price, so prefer
    it whenever it matches the entry's date.
    """
    if not row or not date or entry.get("date") != date:
        return entry
    close, change, prev = row.get("close"), row.get("change"), \
        row.get("prevClose")
    if close is None or change is None or not prev:
        return entry
    entry["price"] = close
    for field in ("open", "high", "low"):
        if row.get(field) is not None:
            entry[field] = row[field]
    entry["prevClose"] = round(prev, 2)
    entry["change"] = round(change, 2)
    entry["changePct"] = round(change / prev * 100, 2)
    return entry


def top(rows, key, n=10, reverse=True):
    vals = [r for r in rows if r.get(key) is not None]
    vals.sort(key=lambda r: r[key], reverse=reverse)
    return vals[:n]


def slim(r, **extra):
    out = {k: r.get(k) for k in
           ("code", "name", "market", "close", "changePct", "volumeLots",
            "amountYi", "isLimitUp", "isLimitDown")}
    if out.get("changePct") is not None:
        out["changePct"] = round(out["changePct"], 2)
    if out.get("volumeLots") is not None:
        out["volumeLots"] = round(out["volumeLots"])
    if out.get("amountYi") is not None:
        out["amountYi"] = round(out["amountYi"], 2)
    out.update(extra)
    return out


def section_volume_limit(rows, date):
    stocks = [r for r in rows if is_common_stock(r["code"])]
    vol = [slim(r) for r in top(stocks, "volumeLots")]
    amt = [slim(r) for r in top(stocks, "amountYi")]
    ups, dns = [], []
    for r in stocks:
        if r.get("isLimitUp"):
            tag = "一字漲停" if r["open"] == r["high"] == r["low"] == r["close"] else None
            ups.append(slim(r, tag=tag))
        elif r.get("isLimitDown"):
            tag = "一字跌停" if r["open"] == r["high"] == r["low"] == r["close"] else None
            dns.append(slim(r, tag=tag))
    ups.sort(key=lambda r: -(r["amountYi"] or 0))
    dns.sort(key=lambda r: -(r["amountYi"] or 0))
    return {
        "volume": {"date": date, "leftTitle": "成交量排行", "left": vol,
                   "rightTitle": "成交額排行", "right": amt,
                   "note": "上市＋上櫃個股合併（不含 ETF、權證、興櫃），盤後官方資料。"},
        "limit": {"date": date, "leftTitle": "漲停股", "left": ups[:10],
                  "leftTotal": len(ups), "rightTitle": "跌停股",
                  "right": dns[:10], "rightTotal": len(dns),
                  "note": "以收盤價等於當日漲跌停價判定（含一字漲跌停），依成交額排序取前 10；上市＋上櫃個股，不含 ETF、興櫃。"},
    }


def twse_shares():
    """Issued shares per listed company, for index contribution."""
    url = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
    data = fetch_json(url)
    out = {}
    for r in data:
        code = str(r.get("公司代號", "")).strip()
        shares = num(r.get("已發行普通股數或TDR原股發行股數"))
        if code and shares:
            out[code] = shares
    return out


def section_contribution(rows, date, prev_index):
    shares = twse_shares()
    listed = [r for r in rows if r["market"] == "上市"
              and is_common_stock(r["code"]) and r["code"] in shares
              and r["prevClose"]]
    total_prev_cap = sum(shares[r["code"]] * r["prevClose"] for r in listed)
    if not total_prev_cap or not prev_index:
        raise RuntimeError("contribution inputs missing")
    for r in listed:
        r["contribPts"] = (shares[r["code"]] * (r["change"] or 0)
                           / total_prev_cap * prev_index)
    pos = [slim(r, contribPts=round(r["contribPts"], 2))
           for r in top(listed, "contribPts") if r["contribPts"] > 0]
    neg = [slim(r, contribPts=round(r["contribPts"], 2))
           for r in top(listed, "contribPts", reverse=False)
           if r["contribPts"] < 0]
    return {"date": date, "leftTitle": "正貢獻前 10", "left": pos,
            "rightTitle": "負貢獻前 10", "right": neg,
            "note": "貢獻點數依「發行股數×漲跌金額÷上市總市值×前日指數」估算；上櫃股票不在加權指數成分內，故只有上市股。"}


_INST_TOTALS_CACHE = {}


def inst_totals(rows, date_iso, inst_map=None):
    """三大法人各自買賣超金額（億）for one day.

    TWSE part is the official BFI82U amount (fetch_bfi82u_day, defined
    below: 外資 = 外資及陸資 + 外資自營商，自營 = 自行買賣 + 避險）.
    TPEx publishes net lots only, so the OTC part is estimated per
    category as net lots x close (same method as the market strip
    total) and labelled as an estimate. Returns None when BFI82U has
    not published yet.
    """
    if date_iso in _INST_TOTALS_CACHE:
        return _INST_TOTALS_CACHE[date_iso]
    twse = fetch_bfi82u_day(date_iso)
    if not twse:
        return None
    inst_map = INST_MAP if inst_map is None else inst_map
    otc = {"foreignYi": 0.0, "trustYi": 0.0, "dealerYi": 0.0}
    has_otc = False
    for r in rows:
        if r.get("market") != "上櫃":
            continue
        vals = inst_map.get(r["code"])
        if not vals:
            continue
        has_otc = True
        close = r.get("close") or 0
        otc["foreignYi"] += (vals[0] or 0) * close / 1e5
        otc["trustYi"] += (vals[1] or 0) * close / 1e5
        otc["dealerYi"] += (vals[2] or 0) * close / 1e5
    otc = {k: round(v, 2) for k, v in otc.items()}
    combined = {k: round(twse[k] + otc[k], 2) for k in otc}
    out = dict(combined)
    out["totalYi"] = round(sum(combined.values()), 2)
    out["twse"] = twse
    out["twseYi"] = round(sum(twse.values()), 2)
    out["otcEst"] = otc
    out["otcEstYi"] = round(sum(otc.values()), 2)
    out["date"] = date_iso
    out["note"] = ("上市為證交所 BFI82U 官方金額（外資含外資自營商、"
                   "自營含自行買賣＋避險）；上櫃無官方金額，"
                   "以買賣超張數×收盤價估算後併入。"
                   if has_otc else
                   "上市為證交所 BFI82U 官方金額（外資含外資自營商、"
                   "自營含自行買賣＋避險）；上櫃估算尚無資料，未併入。")
    _INST_TOTALS_CACHE[date_iso] = out
    return out


def section_institutional(rows_by_code, date_compact):
    inst = {}
    # TWSE T86
    url = ("https://www.twse.com.tw/fund/T86?response=json"
           f"&date={date_compact}&selectType=ALLBUT0999")
    d = fetch_json(url)
    if d.get("stat") == "OK":
        fields = d.get("fields", [])
        idx = {f: i for i, f in enumerate(fields)}
        def col(r, names):
            for n in names:
                if n in idx:
                    v = num(r[idx[n]])
                    if v is not None:
                        return v / 1000
            return 0
        for r in d.get("data", []):
            code = str(r[0]).strip()
            foreign = col(r, ["外陸資買賣超股數(不含外資自營商)",
                              "外資買賣超股數"])
            trust = col(r, ["投信買賣超股數"])
            dealer = col(r, ["自營商買賣超股數"])
            total = col(r, ["三大法人買賣超股數"])
            inst[code] = (foreign, trust, dealer, total)
    INST_MAP.update(inst)
    # TPEx institutional (latest day)
    try:
        data = fetch_json(
            "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading")
        for r in data:
            # TPEx openapi keys are unstable (stray spaces / invisible
            # chars in some responses broke the foreign column);
            # normalize keys before lookup.
            r = {re.sub(r"[^A-Za-z0-9-]", "", str(k)): v
                 for k, v in r.items()}
            code = str(r.get("SecuritiesCompanyCode", "")).strip()
            if not code or code in inst:
                continue
            def g(*keys):
                for k in keys:
                    v = num(r.get(k))
                    if v is not None:
                        return v / 1000
                return 0
            foreign = g("ForeignInvestorsIncludeMainlandAreaInvestors-Difference",
                        "ForeignInvestors-Difference")
            trust = g("SecuritiesInvestmentTrustCompanies-Difference")
            dealer = g("Dealers-Difference")
            total = g("TotalDifference")
            if total == 0:
                total = foreign + trust + dealer
            inst[code] = (foreign, trust, dealer, total)
    except Exception as e:
        print("TPEx institutional failed:", e, file=sys.stderr)
    INST_MAP.update(inst)
    merged = []
    for code, (f, t, dl, total) in inst.items():
        r = rows_by_code.get(code)
        if not r or not is_common_stock(code):
            continue
        merged.append(slim(r, foreignLots=round(f), trustLots=round(t),
                           dealerLots=round(dl), instTotalLots=round(total)))
    buy = sorted(merged, key=lambda r: -r["instTotalLots"])[:10]
    sell = sorted(merged, key=lambda r: r["instTotalLots"])[:10]
    date_iso = (f"{date_compact[:4]}-{date_compact[4:6]}-"
                f"{date_compact[6:8]}")
    totals = None
    try:
        totals = inst_totals(list(rows_by_code.values()), date_iso, inst)
    except Exception as e:
        print("institutional totals failed:", e, file=sys.stderr)
    return {"date": None, "leftTitle": "三大法人買超前 10", "left": buy,
            "rightTitle": "三大法人賣超前 10", "right": sell,
            "totals": totals,
            "note": "外資＋投信＋自營合計買賣超（張），上市＋上櫃個股合併；約下午 3 點後更新當日數字。"}


def section_margin(rows_by_code, date_compact):
    margin = {}
    url = ("https://www.twse.com.tw/exchangeReport/MI_MARGN?response=json"
           f"&date={date_compact}&selectType=ALL")
    d = fetch_json(url)
    if d.get("stat") == "OK":
        for table in d.get("tables", []):
            fields = table.get("fields") or []
            if fields and fields[0] == "項目":
                for r in table.get("data", []):
                    if str(r[0]).startswith("融資金額"):
                        prev, today = num(r[4]), num(r[5])  # 仟元
                        if prev is not None and today is not None:
                            TWSE_MARGIN_AMT[date_compact] = \
                                round((today - prev) * 1000 / 1e8, 2)
                continue
            if "代號" not in fields:
                continue
            idx = {f: i for i, f in enumerate(fields)}
            # 融資 columns: 買進 賣出 現金償還 前日餘額 今日餘額 限額
            for r in table.get("data", []):
                code = str(r[idx["代號"]]).strip()
                # find 今日餘額 columns (融資 first, 融券 second)
                today_idx = [i for i, f in enumerate(fields) if f == "今日餘額"]
                prev_idx = [i for i, f in enumerate(fields) if f == "前日餘額"]
                limit_idx = [i for i, f in enumerate(fields) if f == "限額"]
                if not today_idx or not prev_idx:
                    continue
                bal = num(r[today_idx[0]])
                prev = num(r[prev_idx[0]])
                lim = num(r[limit_idx[0]]) if limit_idx else None
                if bal is None or prev is None:
                    continue
                margin[code] = (bal, bal - prev,
                                bal / lim * 100 if lim else None)
    try:
        data = fetch_json(
            "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance")
        for r in data:
            code = str(r.get("SecuritiesCompanyCode", "")).strip()
            if not code or code in margin:
                continue
            bal = num(r.get("MarginPurchaseBalance"))
            prev = num(r.get("MarginPurchaseBalancePreviousDay"))
            lim = num(r.get("MarginPurchaseQuota"))
            if bal is None or prev is None:
                continue
            margin[code] = (bal, bal - prev, bal / lim * 100 if lim else None)
    except Exception as e:
        print("TPEx margin failed:", e, file=sys.stderr)
    MARGIN_MAP.update(margin)
    merged = []
    for code, (bal, delta, use) in margin.items():
        r = rows_by_code.get(code)
        if not r or not is_common_stock(code):
            continue
        merged.append(slim(r, marginBalanceLots=round(bal),
                           marginDeltaLots=round(delta),
                           marginUsePct=round(use, 2) if use else None))
    inc = sorted(merged, key=lambda r: -r["marginDeltaLots"])[:10]
    dec = sorted(merged, key=lambda r: r["marginDeltaLots"])[:10]
    return {"date": None, "leftTitle": "融資增加前 10", "left": inc,
            "rightTitle": "融資減少前 10", "right": dec,
            "note": "融資餘額單日增減（張），上市＋上櫃個股合併；晚間資料公布後更新，未公布時顯示前一交易日。"}


# ------------------------------------------------------------- market strip
def _yahoo_index_intraday(date):
    """TAIEX intraday 5-min closes for `date` from Yahoo ^TWII.

    TWSE has no free historical intraday index series endpoint, so this
    one card uses Yahoo (noted in README/UI). Returns dict or None.
    After the close it is that day's full 09:00-13:30 session; if the
    requested date is unavailable the latest session is returned with
    its own date so the UI can label it honestly.
    """
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote("^TWII") + "?range=5d&interval=5m")
    d = fetch_json(url)
    result = (d.get("chart", {}).get("result") or [None])[0]
    if not result:
        return None
    ts = result.get("timestamp") or []
    closes = (result.get("indicators", {}).get("quote") or [{}])[0] \
        .get("close") or []
    by_day = {}
    for t, c in zip(ts, closes):
        if c is None:
            continue
        dt = datetime.fromtimestamp(t, TPE)
        by_day.setdefault(dt.strftime("%Y-%m-%d"), []).append(
            [dt.strftime("%H:%M"), round(c, 2)])
    if not by_day:
        return None
    day = date if date in by_day else max(by_day)
    days = sorted(by_day)
    prev_close = None
    idx = days.index(day)
    if idx > 0 and by_day[days[idx - 1]]:
        prev_close = by_day[days[idx - 1]][-1][1]
    return {"date": day, "points": by_day[day], "prevClose": prev_close,
            "source": "Yahoo Finance ^TWII 5分鐘"}


def build_market(rows, date, date_compact, old, inst_ready, margin_ready):
    """Market overview strip data -> data.json `market`.

    Official TWSE/TPEx sources; the only estimates are the TPEx parts
    of institutional amount and margin-amount change (TPEx publishes
    lots, not amounts), computed as lots x close and labelled as such.
    Each sub-field keeps its previous value/date when its source has
    not published yet (14:37 run keeps 15:37/21:37 fields, etc.).
    """
    m = dict(old or {})
    m["date"] = date
    raw = TWSE_MARKET_RAW.get(date_compact, {})
    if raw.get("taiex"):
        m["taiex"] = dict(raw["taiex"], date=date)
    stocks = [r for r in rows if is_common_stock(r["code"])]
    m["limitUp"] = sum(1 for r in stocks if r.get("isLimitUp"))
    m["limitDown"] = sum(1 for r in stocks if r.get("isLimitDown"))
    # TPEx index (official openapi, current month daily list)
    try:
        for r in fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_index"):
            if str(r.get("Date")) == date_compact:
                close, chg = num(r.get("Close")), num(r.get("Change"))
                prev = close - chg if close is not None and chg is not None \
                    else None
                m["otcIndex"] = {
                    "value": close, "change": chg,
                    "changePct": round(chg / prev * 100, 2) if prev else None,
                    "date": date}
                break
    except Exception as e:
        print("market TPEx index failed:", e, file=sys.stderr)
    # Traded amount: TWSE total (MI_INDEX 總計) + TPEx total
    try:
        d = fetch_json(
            "https://www.tpex.org.tw/web/stock/aftertrading/"
            "daily_close_quotes/stk_quote_result.php?l=zh-tw&o=json&d="
            + _roc_slash(date))
        otc_amt = None
        for table in d.get("tables", []):
            v = num(table.get("totalTradingAmount"))
            if v is not None:
                otc_amt = round(v / 1e8, 2)
                break
        if raw.get("amountYi") is not None and otc_amt is not None \
                and str(d.get("date")) == date_compact:
            m["amount"] = {"totalYi": round(raw["amountYi"] + otc_amt, 2),
                           "twseYi": raw["amountYi"], "otcYi": otc_amt,
                           "date": date}
    except Exception as e:
        print("market TPEx amount failed:", e, file=sys.stderr)
    # Institutional total amount （億）: TWSE BFI82U official +
    # TPEx estimate (net lots x close; TPEx publishes lots only).
    if inst_ready:
        try:
            totals = inst_totals(rows, date)
            if totals:
                m["inst"] = dict(totals)
        except Exception as e:
            print("market institutional amount failed:", e, file=sys.stderr)
    # Margin amount change （億）: TWSE official 融資金額 delta +
    # TPEx estimate (balance delta lots x close).
    if margin_ready and date_compact in TWSE_MARGIN_AMT:
        otc_est = sum(
            (MARGIN_MAP.get(r["code"], (0, 0, None))[1] or 0) * r["close"]
            for r in rows if r["market"] == "上櫃") / 1e5
        twse_yi = TWSE_MARGIN_AMT[date_compact]
        m["margin"] = {"deltaYi": round(twse_yi + otc_est, 2),
                       "twseYi": twse_yi, "otcEstYi": round(otc_est, 2),
                       "date": date}
    # Intraday TAIEX line (Yahoo; see _yahoo_index_intraday)
    try:
        intra = _yahoo_index_intraday(date)
        if intra:
            if intra["date"] == date and m.get("taiex", {}).get("change") \
                    is not None and m["taiex"].get("value") is not None:
                intra["prevClose"] = round(
                    m["taiex"]["value"] - m["taiex"]["change"], 2)
            m["intraday"] = intra
    except Exception as e:
        print("market intraday failed:", e, file=sys.stderr)
    return m


# ------------------------------------------------------------------- Yahoo
def yahoo_chart(symbol, range_="6mo", interval="1d"):
    key = (symbol, range_, interval)
    if key in _CHART_CACHE:
        return _CHART_CACHE[key]
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol)
           + f"?range={range_}&interval={interval}")
    d = fetch_json(url)
    result = (d.get("chart", {}).get("result") or [None])[0]
    if not result:
        return None
    ts = result.get("timestamp") or []
    q = (result.get("indicators", {}).get("quote") or [{}])[0]
    bars = []
    for i, t in enumerate(ts):
        o, h, l, c = (q.get(k, [None] * len(ts))[i]
                      for k in ("open", "high", "low", "close"))
        v = q.get("volume", [None] * len(ts))[i]
        if c is None:
            continue
        # Yahoo occasionally returns a bar with null open/high/low but a
        # valid close (0050 on 2026-12-17). Dropping the whole bar made
        # bars[-2] jump back two trading days, so changePct was computed
        # against the wrong prevClose (+4.05% instead of +0.06%).
        # Keep the bar, filling missing OHL with the close.
        o = c if o is None else o
        h = c if h is None else h
        l = c if l is None else l
        day = datetime.fromtimestamp(t, TPE).strftime("%Y-%m-%d")
        bars.append([day, round(o, 2), round(h, 2), round(l, 2),
                     round(c, 2), int(v or 0)])
    meta = result.get("meta", {})
    out = {"bars": bars, "meta": meta}
    _CHART_CACHE[key] = out
    return out


def normalize_monthly(bars):
    """Yahoo 1mo bars -> one bar per calendar month, date=YYYY-MM-01.
    Yahoo appends an extra partial bar for the current month; keep the
    fullest (largest-volume) bar per month."""
    by_month = {}
    for b in bars or []:
        month = b[0][:7]
        cur = by_month.get(month)
        if cur is None or (b[5] or 0) > (cur[5] or 0):
            by_month[month] = [month + "-01", b[1], b[2], b[3], b[4],
                               int(b[5] or 0)]
    return [by_month[m] for m in sorted(by_month)][-MONTHLY_BARS:]


def merge_current_month(monthly, daily):
    """Recompute the latest month from daily bars so the in-progress
    month matches the daily chart exactly (close/high/low/volume)."""
    monthly = [list(b) for b in (monthly or [])]
    if not daily:
        return monthly[-MONTHLY_BARS:]
    month = daily[-1][0][:7]
    md = [b for b in daily if b[0][:7] == month]
    if not md:
        return monthly[-MONTHLY_BARS:]
    agg = [month + "-01", md[0][1], max(b[2] for b in md),
           min(b[3] for b in md), md[-1][4],
           int(sum(b[5] or 0 for b in md))]
    if monthly and monthly[-1][0][:7] == month:
        # Daily history may start mid-month for new listings; only
        # replace when it covers from the month's first days or the
        # stored monthly bar is clearly staler (different close).
        monthly[-1] = agg
    else:
        monthly.append(agg)
    return monthly[-MONTHLY_BARS:]


def yahoo_monthly(symbol, daily=None, volume_div=1):
    """~5 years (60) monthly bars; volume_div=1000 stores lots （張）."""
    chart = yahoo_chart(symbol, "5y", "1mo")
    if not chart or not chart.get("bars"):
        return []
    bars = normalize_monthly(chart["bars"])
    if volume_div != 1:
        bars = [[b[0], b[1], b[2], b[3], b[4],
                 round(b[5] / volume_div)] for b in bars]
    return merge_current_month(bars, daily)


def _monday(date_str):
    d = datetime.strptime(date_str, "%Y-%m-%d").date()
    return (d - timedelta(days=d.weekday())).isoformat()


def normalize_weekly(bars):
    """Yahoo 1wk bars -> one bar per Mon-Sun week, date=Monday.
    Yahoo appends an extra partial bar for the current week; keep the
    fullest (largest-volume) bar per week."""
    by_week = {}
    for b in bars or []:
        week = _monday(b[0])
        cur = by_week.get(week)
        if cur is None or (b[5] or 0) > (cur[5] or 0):
            by_week[week] = [week, b[1], b[2], b[3], b[4], int(b[5] or 0)]
    return [by_week[w] for w in sorted(by_week)][-WEEKLY_BARS:]


def merge_current_week(weekly, daily):
    """Recompute the latest week from daily bars (matches daily chart)."""
    weekly = [list(b) for b in (weekly or [])]
    if not daily:
        return weekly[-WEEKLY_BARS:]
    week = _monday(daily[-1][0])
    wd = [b for b in daily if _monday(b[0]) == week]
    if not wd:
        return weekly[-WEEKLY_BARS:]
    agg = [week, wd[0][1], max(b[2] for b in wd), min(b[3] for b in wd),
           wd[-1][4], int(sum(b[5] or 0 for b in wd))]
    if weekly and weekly[-1][0] == week:
        weekly[-1] = agg
    else:
        weekly.append(agg)
    return weekly[-WEEKLY_BARS:]


def yahoo_weekly(symbol, daily=None, volume_div=1):
    """~3 years (156) weekly bars; volume_div=1000 stores lots （張）."""
    chart = yahoo_chart(symbol, "3y", "1wk")
    if not chart or not chart.get("bars"):
        return []
    bars = normalize_weekly(chart["bars"])
    if volume_div != 1:
        bars = [[b[0], b[1], b[2], b[3], b[4],
                 round(b[5] / volume_div)] for b in bars]
    return merge_current_week(bars, daily)


def yahoo_minute(symbol):
    """Latest-session 1-minute bars from Yahoo (not live: the static
    site refreshes after hours, so this is the most recent session).

    Returns {"date": exchange-local session date, "updatedAt": fetch
    time (Taipei), "bars": [["HH:MM", o, h, l, c, volume], ...]}.
    The frontend aggregates 1m -> 5/15/60m. Volume stays in shares to
    match the daily-bar convention used by the detail page.
    """
    if symbol in _MINUTE_CACHE:
        return _MINUTE_CACHE[symbol]
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + "?range=5d&interval=1m")
    d = fetch_json(url)
    result = (d.get("chart", {}).get("result") or [None])[0]
    if not result:
        return None
    meta = result.get("meta", {})
    try:
        tz = ZoneInfo(meta.get("exchangeTimezoneName") or "Asia/Taipei")
    except Exception:
        tz = TPE
    ts = result.get("timestamp") or []
    q = (result.get("indicators", {}).get("quote") or [{}])[0]
    by_date = {}
    for i, t in enumerate(ts):
        o, h, l, c = (q.get(k, [None] * len(ts))[i]
                      for k in ("open", "high", "low", "close"))
        v = q.get("volume", [None] * len(ts))[i]
        if None in (o, h, l, c):
            continue
        dt = datetime.fromtimestamp(t, tz)
        by_date.setdefault(dt.strftime("%Y-%m-%d"), []).append(
            [dt.strftime("%H:%M"), round(o, 2), round(h, 2),
             round(l, 2), round(c, 2), int(v or 0)])
    if not by_date:
        return None
    # Latest session with a meaningful number of bars (skip stray
    # partial sessions Yahoo occasionally appends).
    date = max(by_date)
    if len(by_date[date]) < 30 and len(by_date) > 1:
        date = sorted(by_date)[-2]
    out = {"date": date,
           "updatedAt": datetime.now(TPE).isoformat(timespec="seconds"),
           "bars": by_date[date]}
    _MINUTE_CACHE[symbol] = out
    return out


def prefetch_minutes(symbols):
    from concurrent.futures import ThreadPoolExecutor
    todo = [s for s in dict.fromkeys(symbols) if s not in _MINUTE_CACHE]
    def one(sym):
        try:
            yahoo_minute(sym)
        except Exception:
            pass
    if todo:
        with ThreadPoolExecutor(max_workers=10) as ex:
            list(ex.map(one, todo))


def prefetch_charts(symbols, range_="3mo", interval="1d"):
    from concurrent.futures import ThreadPoolExecutor
    todo = [s for s in dict.fromkeys(symbols)
            if (s, range_, interval) not in _CHART_CACHE]
    def one(sym):
        try:
            yahoo_chart(sym, range_, interval)
        except Exception:
            pass
    if todo:
        with ThreadPoolExecutor(max_workers=10) as ex:
            list(ex.map(one, todo))


def yahoo_intraday(symbol):
    try:
        d = yahoo_chart(symbol, "1d", "5m")
        if not d:
            return []
        return [b[4] for b in d["bars"]]
    except Exception:
        return []


def yahoo_news(code, name):
    """Related news via Google News RSS (zh-TW); title must mention
    the company name or code, otherwise the list stays empty."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime
    try:
        q = urllib.parse.quote(f"{code} {name}")
        url = (f"https://news.google.com/rss/search?q={q}"
               "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            root = ET.fromstring(r.read())
        out = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            # Google appends " - 來源" to titles
            clean = title.rsplit(" - ", 1)[0] if " - " in title else title
            if name not in clean and code not in clean:
                continue
            src = item.find("source")
            pub = item.findtext("pubDate")
            try:
                published = parsedate_to_datetime(pub).astimezone(TPE).isoformat() if pub else None
            except Exception:
                published = None
            out.append({
                "title": clean,
                "publisher": src.text if src is not None else "",
                "link": item.findtext("link") or "",
                "publishedAt": published,
            })
            if len(out) >= 5:
                break
        return out
    except Exception:
        return []


def indicators(bars):
    closes = [b[4] for b in bars]
    def ma(n, i):
        return sum(closes[i - n + 1:i + 1]) / n if i >= n - 1 else None
    # KD
    K = D = 50.0
    ks, ds = [], []
    for i, b in enumerate(bars):
        win = bars[max(0, i - 8):i + 1]
        lo = min(x[3] for x in win); hi = max(x[2] for x in win)
        rsv = 50 if hi == lo else (b[4] - lo) / (hi - lo) * 100
        K = K * 2 / 3 + rsv / 3; D = D * 2 / 3 + K / 3
        ks.append(K); ds.append(D)
    def ema(vals, n):
        k = 2 / (n + 1); e = vals[0]; out = []
        for v in vals:
            e = v * k + e * (1 - k); out.append(e)
        return out
    dif = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    dea = ema(dif, 9)
    hist = [2 * (a - b) for a, b in zip(dif, dea)]
    return closes, ks, ds, hist, ma


def _fetch_json_identity(url, timeout=10):
    """fetch_json variant without gzip, with Range resume: the TWSE
    t187ap05/06 summaries truncate mid-body (IncompleteRead) often,
    worse with gzip, verified 2026-12-30. Resume from the partial
    byte count; if the server ignores Range, restart clean."""
    import http.client
    data = b""
    last = None
    for _ in range(10):
        headers = dict(UA, **{"Accept-Encoding": "identity"})
        if data:
            headers["Range"] = f"bytes={len(data)}-"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                if data and r.status == 200:
                    data = b""  # Range ignored: full body follows
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    data += chunk
            return json.loads(data.decode("utf-8", "replace"))
        except http.client.IncompleteRead as e:
            last = e
            data += e.partial or b""
        except Exception as e:
            last = e  # timeouts before any byte also retry
    raise last


def _ai_fundamentals():
    """{code: {revYoY, grossMargin, opIncome, netIncome}} from official
    MOPS summaries republished by TWSE/TPEx openapi:
    t187ap05 monthly revenue, t187ap06 ci income statement (general
    industry format only; financials etc. have no gross margin here).
    Any source failing just leaves that part empty."""
    from concurrent.futures import ThreadPoolExecutor
    urls = {
        "rev_tw": "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
        "rev_otc": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O",
        "inc_tw": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci",
        "inc_otc": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci",
    }
    out = {}
    def one(item):
        key, url = item
        try:
            return key, _fetch_json_identity(url, timeout=15)
        except Exception as e:
            print(f"ai fundamentals {key} failed:", e, file=sys.stderr)
            return key, []
    with ThreadPoolExecutor(max_workers=4) as ex:
        results = dict(ex.map(one, urls.items()))
    for key in ("rev_tw", "rev_otc"):
        for r in results.get(key) or []:
            code = str(r.get("公司代號", "")).strip()
            yoy = num(r.get("營業收入-去年同月增減(%)"))
            if code and yoy is not None:
                out.setdefault(code, {})["revYoY"] = round(yoy, 1)
    for key in ("inc_tw", "inc_otc"):
        for r in results.get(key) or []:
            code = str(r.get("公司代號") or
                       r.get("SecuritiesCompanyCode") or "").strip()
            rev = num(r.get("營業收入"))
            gross = num(r.get("營業毛利（毛損）淨額"))
            if gross is None:
                gross = num(r.get("營業毛利（毛損）"))
            if not code or not rev:
                continue
            d = out.setdefault(code, {})
            if gross is not None:
                d["grossMargin"] = round(gross / rev * 100, 1)
            d["opIncome"] = num(r.get("營業利益（損失）"))
            d["netIncome"] = num(r.get("本期淨利（淨損）"))
            d["nonOp"] = num(r.get("營業外收入及支出"))
    return out


def _ai_local_json(path, key):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get(key, {}) or {}
    except Exception:
        return {}


def ai_strong(rows, date):
    """AI自動追蹤強勢股: trend + chips + fundamentals, no chasing the
    first breakout bar. Hard-ish filters: above a rising MA60, MA5>MA10
    >MA20 alignment, MA20 deviation >12% excluded. Types: 短線拉回
    (breakout then volume-shrinking pullback to neckline/MA), 波段
    (rising MA60 + alignment + same-industry peers strengthening),
    飆股候選 (波段 + 千張大戶 up + revenue YoY up + inst 5d buying).
    No branch （分點） or tick （外內盤） data is used: institutional
    5-day flow, 千張大戶 and margin stand in for chips, labelled as
    such in the note."""
    cands = [r for r in rows if is_common_stock(r["code"])
             and (r["amountYi"] or 0) >= 1.5
             and r["changePct"] is not None]
    cands.sort(key=lambda r: -(min(r["amountYi"], 100) / 10
                               + max(r["changePct"], -5)))
    cands = cands[:120]
    prefetch_charts([r["code"] + (".TW" if r["market"] == "上市" else ".TWO")
                     for r in cands], range_="6mo")
    chips = _ai_local_json(CHIPS_PATH, "stocks")
    industry = _ai_local_json(COMPARE_PATH, "industry")
    fund = _ai_fundamentals()

    # First pass: technicals per candidate.
    tech = {}
    for r in cands:
        sym = r["code"] + (".TW" if r["market"] == "上市" else ".TWO")
        try:
            chart = yahoo_chart(sym, "6mo", "1d")
        except Exception:
            chart = None
        if not chart or len(chart["bars"]) < 70:
            continue
        bars = chart["bars"]
        closes, ks, ds, hist, ma = indicators(bars)
        i = len(bars) - 1
        m5, m10, m20, m60 = ma(5, i), ma(10, i), ma(20, i), ma(60, i)
        m60_prev = ma(60, i - 5)
        if not (m5 and m10 and m20 and m60 and m60_prev):
            continue
        dev20 = (closes[i] - m20) / m20 * 100
        if dev20 > 12:
            continue  # 離均線太遠，不追高
        vols = [b[5] for b in bars]
        avg_vol = sum(vols[-21:-1]) / 20 if len(vols) > 20 else 0
        vol_ratio = vols[-1] / avg_vol if avg_vol else 0
        b = bars[-1]
        close_pos = ((b[4] - b[3]) / (b[2] - b[3])
                     if b[2] > b[3] else 0.5)
        # ATR20 (simple mean of true range).
        trs = []
        for j in range(i - 19, i + 1):
            pc = closes[j - 1]
            trs.append(max(bars[j][2] - bars[j][3],
                           abs(bars[j][2] - pc), abs(bars[j][3] - pc)))
        atr = sum(trs) / len(trs) if trs else 0
        # 短線拉回: volume breakout of prior-20d high within last
        # 10 sessions, now pulling back near neckline/MA10/MA20 on
        # shrinking volume without breaking the neckline.
        pullback, neckline = False, None
        for j in range(max(21, i - 10), i):
            prior_high = max(x[2] for x in bars[j - 20:j])
            prior_avg = sum(vols[j - 20:j]) / 20
            if closes[j] > prior_high and prior_avg \
                    and vols[j] > 1.5 * prior_avg:
                neckline = prior_high
                near = any(abs(closes[i] - x) / x <= 0.03
                           for x in (neckline, m10, m20) if x)
                if near and closes[i] >= neckline * 0.97 \
                        and vols[i] < 0.7 * vols[j] and vol_ratio < 1.2:
                    pullback = True
                break
        tech[r["code"]] = {
            "r": r, "bars": bars, "closes": closes, "ks": ks, "ds": ds,
            "hist": hist, "m5": m5, "m10": m10, "m20": m20, "m60": m60,
            "m60_rising": m60 > m60_prev, "dev20": dev20,
            "vol_ratio": vol_ratio, "avg_vol": avg_vol,
            "close_pos": close_pos, "atr": atr,
            "pullback": pullback, "neckline": neckline,
            "aligned": m5 > m10 > m20,
            "above60": closes[i] > m60,
        }
    # Same-industry synchronised strengthening (candidate pool count).
    ind_strong = {}
    for code, t in tech.items():
        if t["above60"] and t["aligned"]:
            ind = (industry.get(code) or [None, None])[1]
            if ind:
                ind_strong[ind] = ind_strong.get(ind, 0) + 1

    scored = []
    for code, t in tech.items():
        r, closes = t["r"], t["closes"]
        i = len(t["bars"]) - 1
        score, reasons, risks = 0.0, [], []
        # --- trend ---
        if t["above60"]:
            score += 15; reasons.append("站上季線")
        else:
            score -= 20; risks.append("季線之下")
        if t["m60_rising"]:
            score += 10; reasons.append("季線翻揚")
        else:
            score -= 5
        if t["aligned"]:
            score += 15; reasons.append("5/10/20多頭排列")
        elif t["m5"] > t["m20"]:
            score += 6
        if closes[i] > t["m20"]:
            score += 8
        dev = t["dev20"]
        if 0 <= dev <= 5:
            score += 6; reasons.append(f"MA20乖離{dev:.1f}%")
        elif 5 < dev <= 8:
            score += 2
        elif dev > 8:
            score -= 10; risks.append(f"乖離過大{dev:.0f}%")
        # --- momentum (capped: no bonus for chasing limit-up) ---
        score += max(-3, min(r["changePct"], 6)) * 2
        vr = t["vol_ratio"]
        if 1.2 <= vr <= 3:
            score += min(vr, 3) * 3; reasons.append(f"量比{vr:.1f}倍")
        elif vr > 5:
            score -= 5; risks.append("量爆")
        if t["close_pos"] > 0.8:
            score += 5; reasons.append("收盤近最高")
        elif t["close_pos"] < 0.3:
            score -= 5; risks.append("收盤偏低")
        if t["ks"][-2] <= t["ds"][-2] and t["ks"][-1] > t["ds"][-1]:
            score += 5; reasons.append("KD黃金交叉")
        if t["hist"][-1] > 0:
            score += 5
        if t["ks"][-1] > 85:
            score -= 8; risks.append("KD過熱")
        if t["pullback"]:
            score += 15; reasons.append("突破後拉回量縮不破")
        ind = (industry.get(code) or [None, None])[1]
        sync = ind_strong.get(ind, 0) if ind else 0
        if sync >= 2:
            score += min(sync - 1, 4) * 3
            reasons.append(f"{ind}族群{sync}檔同步")
        # --- chips ---
        chip = chips.get(code) or {}
        inst5 = (chip.get("inst5") or {}).get("total")
        avg_lots = t["avg_vol"] / 1000 if t["avg_vol"] else 0
        if inst5 is not None and avg_lots:
            ratio = inst5 / avg_lots
            if inst5 > 0:
                score += min(12, ratio * 12)
                reasons.append(f"法人近5日買超{round(inst5)}張")
            elif inst5 < 0:
                score -= min(8, abs(ratio) * 8)
                risks.append("法人近5日賣超")
        inst_today = (INST_MAP.get(code) or (0, 0, 0, 0))[3]
        if inst_today > 0:
            score += 5; reasons.append(f"法人今日買超{round(inst_today)}張")
        tdcc = chip.get("tdcc") or {}
        big_chg = tdcc.get("changePctPt")
        if big_chg is not None:
            if big_chg > 0:
                score += min(10, big_chg * 10)
                reasons.append(f"千張大戶+{big_chg:.2f}百分點")
            elif big_chg < -0.3:
                score -= 5; risks.append("千張大戶下降")
        margin = MARGIN_MAP.get(code)
        if margin:
            bal, delta = margin[0] or 0, margin[1] or 0
            if delta > 1000 or (delta > 500 and bal
                                and delta / bal > 0.05):
                score -= 10; risks.append(f"融資暴增{round(delta)}張")
            elif delta > 500:
                score -= 3; risks.append(f"融資增{round(delta)}張")
        # --- fundamentals ---
        f = fund.get(code) or {}
        rev_yoy, gm = f.get("revYoY"), f.get("grossMargin")
        if rev_yoy is not None:
            if rev_yoy > 20:
                score += 10; reasons.append(f"月營收年增{rev_yoy:.0f}%")
            elif rev_yoy > 0:
                score += 5; reasons.append(f"月營收年增{rev_yoy:.0f}%")
            else:
                score -= 5
                if r["changePct"] > 3 or dev > 5:
                    risks.append("題材未驗證：營收年減")
        if gm is not None:
            if gm >= 30:
                score += 8; reasons.append(f"毛利率{gm:.0f}%")
            elif gm >= 15:
                score += 4
            elif gm < 5:
                score -= 4; risks.append(f"毛利率僅{gm:.0f}%")
        op, net = f.get("opIncome"), f.get("netIncome")
        if op is not None and net is not None and net > 0 \
                and (op <= 0 or net > 1.5 * op):
            score -= 10; risks.append("業外疑慮：淨利遠高於營業利益")
        # --- type ---
        wave = t["above60"] and t["m60_rising"] and t["aligned"] \
            and sync >= 2
        if wave and (big_chg or 0) > 0 and (rev_yoy or 0) > 0 \
                and (inst5 or 0) > 0:
            tag = "飆股候選"
        elif t["pullback"]:
            tag = "短線拉回"
        elif wave:
            tag = "波段"
        else:
            tag = "轉強觀察"
        # --- risk levels (not target prices) ---
        close, atr = closes[i], t["atr"]
        defense = max(t["m20"], close - 1.5 * atr)
        if defense >= close:
            defense = close - atr
        swing_low = min(x[3] for x in t["bars"][-20:])
        invalid = min(swing_low, t["neckline"] or swing_low)
        prior_high = max(x[2] for x in t["bars"][-21:-1])
        trim = prior_high if prior_high > close else close + 2 * atr
        risk = {"atr": round(atr, 2), "defense": round(defense, 2),
                "invalid": round(invalid, 2),
                "stress": round(close * 0.97, 2),
                "trim": round(trim, 2)}
        scored.append(slim(r, score=round(score), tag=tag,
                           reasons=reasons[:6], risks=risks[:4],
                           risk=risk))
    scored.sort(key=lambda r: -r["score"])
    return {"date": date, "leftTitle": "AI自動追蹤強勢股 Top 10",
            "left": scored[:10], "rightTitle": None, "right": [],
            "note": ("新選股邏輯（不追突破第一根）：成交額1.5億以上取約120檔，"
                     "站上翻揚季線、5/10/20多頭排列、MA20乖離>12%排除、"
                     "8%以上扣分；類型分短線拉回（帶量突破後拉回頸線/均線"
                     "量縮不破）、波段（季線翻揚＋多頭排列＋同產業同步轉強）、"
                     "飆股候選（波段再加千張大戶週增、月營收年增、法人近5日"
                     "買超）。籌碼以法人近5日、千張大戶週變化、融資增減替代"
                     "（無分點/外內盤資料，不假裝）；融資與千張為最近一批/週"
                     "資料，法人今日數於15:37批後才齊。基本面用官方月營收"
                     "年增與季報毛利率（一般業別彙總，金融等無毛利率留空），"
                     "淨利遠高於營業利益標業外疑慮，股價強但營收年減標題材"
                     "未驗證。點進明細看風控位階（防守/失效/壓力/減碼區，"
                     "非目標價）。僅供參考，非投資建議。")}


def rsi14(closes):
    if len(closes) < 15:
        return 50.0
    gains = losses = 0.0
    for i in range(len(closes) - 14, len(closes)):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0); losses += max(-d, 0)
    if losses == 0:
        return 100.0
    rs = (gains / 14) / (losses / 14)
    return 100 - 100 / (1 + rs)


def _candidate_history(r):
    sym = r["code"] + (".TW" if r["market"] == "上市" else ".TWO")
    try:
        chart = yahoo_chart(sym, "3mo", "1d")
    except Exception:
        return None
    if not chart or len(chart["bars"]) < 25:
        return None
    return chart["bars"]


def section_rebound(rows, date):
    """破底反彈候選: oversold stocks that may be stabilising."""
    cands = [r for r in rows if is_common_stock(r["code"])
             and (r["amountYi"] or 0) >= 1.0
             and r["changePct"] is not None and r["changePct"] < 0]
    cands.sort(key=lambda r: r["changePct"])
    pool = {r["code"]: r for r in cands[:45]}
    for code, vals in INST_MAP.items():
        r = next((x for x in rows if x["code"] == code), None)
        if r and vals[3] > 800 and (r["amountYi"] or 0) >= 1.0:
            pool[code] = r
    prefetch_charts([r["code"] + (".TW" if r["market"] == "上市" else ".TWO")
                     for r in pool.values()])
    scored = []
    for r in pool.values():
        bars = _candidate_history(r)
        if not bars:
            continue
        closes, ks, ds, hist, ma = indicators(bars)
        i = len(bars) - 1
        m20 = ma(20, i)
        if not m20:
            continue
        dev = (closes[i] - m20) / m20 * 100
        if dev > -3:
            continue
        rsi = rsi14(closes)
        vols = [b[5] for b in bars]
        avg_vol = sum(vols[-21:-1]) / 20 if len(vols) > 20 else 0
        vol_ratio = vols[-1] / avg_vol if avg_vol else 0
        score, reasons = 0.0, []
        score += min(abs(dev), 20) * 1.5
        reasons.append(f"MA20乖離{dev:.1f}%")
        if rsi < 35:
            score += min((35 - rsi) * 1.2, 25)
            reasons.append(f"RSI超賣{rsi:.0f}")
        if ks[-1] < 25 and ks[-2] <= ds[-2] and ks[-1] > ds[-1]:
            score += 15; reasons.append("KD低檔金叉")
        elif ks[-1] < 20:
            score += 8; reasons.append("KD低檔")
        if 0 < vol_ratio < 0.7:
            score += 10; reasons.append("量縮止穩")
        b = bars[-1]
        body = abs(b[4] - b[1]); lower = min(b[1], b[4]) - b[3]
        if body > 0 and lower > 2 * body:
            score += 12; reasons.append("長下影線")
        inst = INST_MAP.get(r["code"])
        if inst and inst[3] > 0:
            score += min(15, inst[3] / 300)
            reasons.append(f"法人買超{round(inst[3])}張")
        if b[4] > b[1]:
            score += 5; reasons.append("收紅K")
        scored.append(slim(r, score=round(score), reasons=reasons[:5]))
        time.sleep(0.02)
    scored.sort(key=lambda r: -r["score"])
    return {"date": date, "leftTitle": "破底反彈候選 Top 10",
            "left": scored[:10], "rightTitle": None, "right": [],
            "note": "評分：MA20負乖離幅度、RSI超賣、KD低檔金叉、量縮止穩／長下影線、法人買超；成交額1億以上、乖離小於-3%個股。法人資料為最近一批盤後數字。僅供參考，非投資建議，不保證反彈。"}


def section_pullback(rows, date):
    """高檔回檔警戒: overheated stocks with pullback risk."""
    cands = [r for r in rows if is_common_stock(r["code"])
             and (r["amountYi"] or 0) >= 1.5
             and r["changePct"] is not None]
    cands.sort(key=lambda r: -r["changePct"])
    pool = {r["code"]: r for r in cands[:45]}
    for code, vals in MARGIN_MAP.items():
        r = next((x for x in rows if x["code"] == code), None)
        if r and vals[1] > 800 and (r["amountYi"] or 0) >= 1.5:
            pool[code] = r
    prefetch_charts([r["code"] + (".TW" if r["market"] == "上市" else ".TWO")
                     for r in pool.values()])
    scored = []
    for r in pool.values():
        bars = _candidate_history(r)
        if not bars:
            continue
        closes, ks, ds, hist, ma = indicators(bars)
        i = len(bars) - 1
        m20 = ma(20, i)
        if not m20:
            continue
        dev = (closes[i] - m20) / m20 * 100
        if dev < 5:
            continue
        rsi = rsi14(closes)
        vols = [b[5] for b in bars]
        avg_vol = sum(vols[-21:-1]) / 20 if len(vols) > 20 else 0
        vol_ratio = vols[-1] / avg_vol if avg_vol else 0
        score, reasons = 0.0, []
        score += min(dev, 25) * 1.4
        reasons.append(f"MA20乖離+{dev:.1f}%")
        if rsi > 65:
            score += min((rsi - 65) * 1.2, 25)
            reasons.append(f"RSI過熱{rsi:.0f}")
        if ks[-1] > 85:
            score += 8; reasons.append("KD過熱")
        if r["changePct"] > 0 and 0 < vol_ratio < 0.8:
            score += 12; reasons.append("量價背離")
        b = bars[-1]
        body = abs(b[4] - b[1]); upper = b[2] - max(b[1], b[4])
        if body > 0 and upper > 2 * body:
            score += 12; reasons.append("長上影線")
        margin = MARGIN_MAP.get(r["code"])
        if margin and margin[1] > 0:
            score += min(15, margin[1] / 300)
            reasons.append(f"融資增{round(margin[1])}張")
        inst = INST_MAP.get(r["code"])
        if inst and inst[3] < 0:
            score += min(15, abs(inst[3]) / 300)
            reasons.append(f"法人賣超{round(abs(inst[3]))}張")
        scored.append(slim(r, score=round(score), reasons=reasons[:5]))
        time.sleep(0.02)
    scored.sort(key=lambda r: -r["score"])
    return {"date": date, "leftTitle": "高檔回檔警戒 Top 10",
            "left": scored[:10], "rightTitle": None, "right": [],
            "note": "評分：MA20正乖離幅度、RSI/KD過熱、量價背離、長上影線、融資大增、法人賣超；成交額1.5億以上、乖離大於+5%個股。融資與法人資料為最近一批盤後數字。僅供參考，非投資建議，不保證回檔。"}


# US 走勢比較 benchmarks: Nasdaq Composite + sector ETF per card.
# VT/VOO/QQQ are ETFs themselves -> benchmark only, no sector line.
US_SECTOR_ETF = {
    "NVDA": ("SMH", "半導體ETF"), "AVGO": ("SMH", "半導體ETF"),
    "MRVL": ("SMH", "半導體ETF"), "AMD": ("SMH", "半導體ETF"),
    "LITE": ("SMH", "半導體ETF"),
    "AAPL": ("XLK", "科技ETF"), "DELL": ("XLK", "科技ETF"),
    "CRWV": ("XLK", "科技ETF"),
    "GOOGL": ("XLC", "通訊服務ETF"), "META": ("XLC", "通訊服務ETF"),
    "CAT": ("XLI", "工業ETF"), "VRT": ("XLI", "工業ETF"),
    "COST": ("XLP", "必需消費ETF"),
    "PANW": ("CIBR", "網路安全ETF"), "CRWD": ("CIBR", "網路安全ETF"),
    "XYZ": ("XLF", "金融ETF"), "BRK": ("XLF", "金融ETF"),
    "TDOC": ("XLV", "醫療ETF"),
}


def refresh_gooaye_compare(goo):
    """Refresh goo['compare']: Nasdaq (^IXIC) + sector-ETF daily closes
    (last HIST_BARS) aligned to Nasdaq dates, for the US 走勢比較
    section. A failed series keeps its previous values."""
    old = goo.get("compare") or {}
    old_dates = old.get("dates") or []
    series = {}  # symbol -> {date: close}
    if old.get("nasdaq"):
        series["^IXIC"] = {d: v for d, v in zip(old_dates, old["nasdaq"])
                           if v}
    for sym, vals in (old.get("sectors") or {}).items():
        series[sym] = {d: v for d, v in zip(old_dates, vals) if v}
    wanted = ["^IXIC"] + sorted({v[0] for v in US_SECTOR_ETF.values()})
    updated = 0
    for sym in wanted:
        try:
            chart = yahoo_chart(sym, "2y", "1d")
            bars = (chart or {}).get("bars") or []
            if len(bars) >= 20:
                series[sym] = {b[0]: b[4] for b in bars}
                updated += 1
        except Exception as e:
            print(f"gooaye compare {sym} failed:", e, file=sys.stderr)
    if "^IXIC" not in series or not series["^IXIC"]:
        return False
    dates = sorted(series["^IXIC"])[-HIST_BARS:]
    goo["compare"] = {
        "dates": dates,
        "nasdaq": [series["^IXIC"].get(d) for d in dates],
        "sectors": {sym: [series.get(sym, {}).get(d) for d in dates]
                    for sym in wanted[1:]},
        "map": {k: list(v) for k, v in US_SECTOR_ETF.items()},
    }
    print(f"gooaye compare: {updated}/{len(wanted)} series refreshed, "
          f"{len(dates)} dates {dates[0]}..{dates[-1]}")
    return updated > 0


def refresh_gooaye():
    """Refresh prices in gooaye.json (Gooaye podcast tracking).

    Mentions/episodes are content curated by Muse (listening to new
    episodes); this only updates price/change/sincePercent from Yahoo.
    A failed fetch keeps the card's previous values.
    """
    try:
        with open(GOOAYE_PATH, encoding="utf-8") as f:
            goo = json.load(f)
    except Exception:
        print("gooaye.json missing; skipped", file=sys.stderr)
        return
    eps = goo.get("episodes") or []
    latest_pub = None
    if eps:
        try:
            latest_pub = datetime.strptime(
                max(e["publishedDate"] for e in eps), "%Y-%m-%d").date()
        except Exception:
            latest_pub = None
    ok = 0
    for card in goo.get("cards", []):
        sym = card.get("symbol", "")
        if card.get("market") == "TW":
            candidates = [sym + ".TW", sym + ".TWO"]
        elif sym == "BRK":
            candidates = ["BRK-B"]
        else:
            candidates = [sym.replace(".", "-")]
        # US cards carry ~300 daily bars for the K-line detail view
        # (1-year range + MA240); TW cards use data.json details instead.
        range_ = "2y" if card.get("market") == "US" else "5d"
        chart = None
        for cand in candidates:
            try:
                c = yahoo_chart(cand, range_, "1d")
                if c and len(c.get("bars") or []) >= 2:
                    chart = c
                    break
            except Exception:
                continue
        if chart:
            bars = chart["bars"]
            if card.get("market") == "US":
                card["bars"] = bars[-HIST_BARS:]
                try:
                    mb = yahoo_monthly(cand, card["bars"])
                    if len(mb) >= 12:
                        card["monthlyBars"] = mb
                except Exception:
                    pass  # keep previous monthlyBars
                try:
                    wb = yahoo_weekly(cand, card["bars"])
                    if len(wb) >= 26:
                        card["weeklyBars"] = wb
                except Exception:
                    pass  # keep previous weeklyBars
                try:
                    mbars = yahoo_minute(cand)
                    if mbars and len(mbars.get("bars") or []) >= 30:
                        card["minuteBars"] = mbars
                except Exception:
                    pass  # keep previous minuteBars
            last, prev = bars[-1], bars[-2]
            card["price"] = last[4]
            card["change"] = round(last[4] - prev[4], 2)
            card["changePercent"] = round(
                (last[4] - prev[4]) / prev[4] * 100, 2) if prev[4] else None
            card["asOfDate"] = last[0]
            for m in card.get("mentions", []):
                mc = m.get("mentionClose")
                if mc:
                    m["sincePercent"] = round(
                        (last[4] - mc) / mc * 100, 2)
            ok += 1
        if latest_pub:
            card["isThisWeek"] = any(
                (latest_pub - datetime.strptime(
                    m["publishedDate"], "%Y-%m-%d").date()).days <= 6
                for m in card.get("mentions", [])
                if m.get("publishedDate"))
        time.sleep(0.02)
    try:
        cmp_ok = refresh_gooaye_compare(goo)
    except Exception as e:
        cmp_ok = False
        print("gooaye compare failed:", e, file=sys.stderr)
    if ok or cmp_ok:
        goo["generatedAt"] = datetime.now(TPE).isoformat()
        with open(GOOAYE_PATH, "w", encoding="utf-8") as f:
            json.dump(goo, f, ensure_ascii=False, separators=(",", ":"))
    print(f"gooaye prices refreshed {ok}/{len(goo.get('cards', []))}")


# ------------------------------------------------- cost lines + event marks
def _twse_inst_day(date_compact):
    """{code: (foreign, trust, dealer)} net lots for one day (TWSE T86)."""
    url = ("https://www.twse.com.tw/fund/T86?response=json"
           f"&date={date_compact}&selectType=ALLBUT0999")
    d = fetch_json(url)
    out = {}
    if d.get("stat") != "OK":
        return out
    idx = {f: i for i, f in enumerate(d.get("fields", []))}

    def col(r, names):
        for n in names:
            if n in idx:
                v = num(r[idx[n]])
                if v is not None:
                    return v / 1000
        return 0
    for r in d.get("data", []):
        out[str(r[0]).strip()] = (
            col(r, ["外陸資買賣超股數(不含外資自營商)", "外資買賣超股數"]),
            col(r, ["投信買賣超股數"]),
            col(r, ["自營商買賣超股數"]))
    return out


def _twse_margin_day(date_compact):
    """{code: margin balance lots} for one day (TWSE MI_MARGN)."""
    url = ("https://www.twse.com.tw/exchangeReport/MI_MARGN?response=json"
           f"&date={date_compact}&selectType=ALL")
    d = fetch_json(url)
    out = {}
    if d.get("stat") != "OK":
        return out
    for table in d.get("tables", []):
        fields = table.get("fields") or []
        if "代號" not in fields:
            continue
        idx = {f: i for i, f in enumerate(fields)}
        today_idx = [i for i, f in enumerate(fields) if f == "今日餘額"]
        if not today_idx:
            continue
        for r in table.get("data", []):
            bal = num(r[today_idx[0]])
            if bal is not None:
                out[str(r[idx["代號"]]).strip()] = bal
    return out


def _roc_slash(iso):
    y, m, dd = iso.split("-")
    return f"{int(y) - 1911}/{m}/{dd}"


def _tpex_inst_day(iso):
    """{code: (foreign, trust, dealer)} net lots for one day (TPEx)."""
    url = ("https://www.tpex.org.tw/web/stock/3insti/daily_trade/"
           "3itrade_hedge_result.php?l=zh-tw&o=json&se=EW&t=D&d="
           + _roc_slash(iso))
    d = fetch_json(url)
    out = {}
    for table in d.get("tables", []):
        for r in table.get("data", []):
            if len(r) < 24:
                continue
            # net columns: 外資合計=10, 投信=13, 自營合計=22 (shares)
            out[str(r[0]).strip()] = tuple(
                (num(r[i]) or 0) / 1000 for i in (10, 13, 22))
    return out


def _tpex_margin_day(iso):
    """{code: margin balance lots} for one day (TPEx)."""
    url = ("https://www.tpex.org.tw/web/stock/margin_trading/margin_balance/"
           "margin_bal_result.php?l=zh-tw&o=json&d=" + _roc_slash(iso))
    d = fetch_json(url)
    out = {}
    for table in d.get("tables", []):
        fields = table.get("fields") or []
        if "資餘額" not in fields:
            continue
        bi = fields.index("資餘額")
        for r in table.get("data", []):
            bal = num(r[bi])
            if bal is not None:
                out[str(r[0]).strip()] = bal
    return out


def fetch_cost_days(dates):
    """Batch-fetch institutional net + margin balance for many dates.

    One all-market request per source per date (covers every detail
    stock at once). Returns {iso: {code: (foreign, trust, dealer, bal)}}.
    """
    from concurrent.futures import ThreadPoolExecutor

    # Flatten (date x source) so one slow source/date cannot block
    # the other three sources for that date behind it.
    def one(task):
        iso, kind, fn, arg = task
        try:
            return iso, kind, fn(arg)
        except Exception as e:
            print(f"cost {kind} {iso} {fn.__name__} failed:", e,
                  file=sys.stderr)
            return iso, kind, {}

    tasks = []
    for iso in dates:
        dc = iso.replace("-", "")
        tasks += [(iso, "inst", _twse_inst_day, dc),
                  (iso, "inst", _tpex_inst_day, iso),
                  (iso, "margin", _twse_margin_day, dc),
                  (iso, "margin", _tpex_margin_day, iso)]
    out = {}
    with ThreadPoolExecutor(max_workers=16) as ex:
        for iso, kind, got in ex.map(one, tasks):
            merged = out.setdefault(iso, {})
            for code, v in got.items():
                rec = merged.setdefault(code, [0, 0, 0, None])
                if kind == "inst":
                    rec[:3] = v
                else:
                    rec[3] = v
    return {iso: m for iso, m in out.items() if m}


def _roll_cost(state, net, close):
    """Rolling average-cost estimate. state=[pos_lots, cost|None]."""
    pos, cost = state
    if net > 0:
        cost = close if not pos or cost is None else \
            (cost * pos + close * net) / (pos + net)
        pos += net
    elif net < 0:
        # position proxy exhausted: keep last cost (line stays visible)
        # until new buying resets it at that day's close
        pos = max(0.0, pos + net)
    return [pos, cost]


def enrich_cost_lines(details, old_details):
    """Add estimated cost-line series to each detail (aligned to bars).

    Approximation, labelled 估算 in the UI: over the chart window,
    each actor's position proxy accumulates daily net buying lots;
    buys add at that day's close, sells reduce the position, and the
    last cost is kept when the proxy position reaches zero. 主力 = 外資+投信
    +自營 combined. 融資 uses margin-balance changes the same way,
    seeded with the first day's balance at that day's close.
    Incremental: stocks with a saved state only fetch new dates.
    """
    plans = {}   # code -> (start_index_in_bars, state, old_series_by_date)
    need_dates = set()
    for code, d in details.items():
        bars = d.get("bars") or []
        if len(bars) < 20:
            continue
        old = old_details.get(code, {})
        old_cost, old_state, old_bars = (old.get("cost"), old.get("costState"),
                                        old.get("bars") or [])
        by_date = {}
        if old_cost and old_state and old_bars:
            by_date = {b[0]: {k: (old_cost.get(k) or [None] * len(old_bars))[i]
                              for k in ("main", "foreign", "trust", "margin")}
                       for i, b in enumerate(old_bars)}
            new_idx = [i for i, b in enumerate(bars) if b[0] not in by_date]
            # only incremental when new bars are a suffix
            if not new_idx or new_idx == list(range(new_idx[0], len(bars))):
                plans[code] = (new_idx[0] if new_idx else len(bars),
                               {k: list(v) for k, v in old_state.items()},
                               by_date)
                need_dates.update(bars[i][0] for i in new_idx)
                continue
        # Fresh (re)compute only over the last COST_BARS bars so a
        # longer chart history does not force fetching 300 days of
        # institutional/margin data; earlier bars keep old values if
        # any, else None (UI labels the estimate 近6個月）.
        start = max(0, len(bars) - COST_BARS)
        plans[code] = (start, {"main": [0, None], "foreign": [0, None],
                               "trust": [0, None],
                               "margin": [0, None, None]}, by_date
                       if old_cost and old_bars else {})
        need_dates.update(b[0] for b in bars[start:])
    if not plans:
        return
    days = fetch_cost_days(sorted(need_dates)) if need_dates else {}
    print(f"cost lines: {len(plans)} stocks, fetched {len(days)}/"
          f"{len(need_dates)} dates")
    for code, (start, state, by_date) in plans.items():
        d = details[code]
        bars = d["bars"]
        series = {k: [] for k in ("main", "foreign", "trust", "margin")}
        for i, b in enumerate(bars):
            if i < start:
                prev = by_date.get(b[0], {})
                for k in series:
                    series[k].append(prev.get(k))
                continue
            rec = (days.get(b[0]) or {}).get(code)
            close = b[4]
            if rec is not None:
                f, t, dl, bal = rec
                state["foreign"] = _roll_cost(state["foreign"], f, close)
                state["trust"] = _roll_cost(state["trust"], t, close)
                state["main"] = _roll_cost(state["main"], f + t + dl, close)
                ms = state["margin"]
                if bal is not None:
                    if ms[2] is None:
                        ms = [bal, close if bal > 0 else None, bal]
                    else:
                        ms = _roll_cost(ms[:2], bal - ms[2], close) + [bal]
                    state["margin"] = ms
            for k in series:
                c = state[k][1]
                series[k].append(round(c, 2) if c else None)
        if any(v is not None for v in series["main"]):
            d["cost"] = series
            d["costState"] = state


def fetch_events():
    """{code: [{date, type, label}]} from official sources.

    exdiv: TWSE TWT48U_ALL + TPEx ex-rights/dividend forecast (upcoming).
    disposition: TWSE punish + TPEx disposal (current periods).
    conf/revenue/quarter: filtered from daily 重大訊息
    (t187ap04_L / mopsfin_t187ap04_O, MOPS filings republished by
    TWSE/TPEx openapi); only the latest day is published, so history
    accumulates across runs via merge.
    revenue/quarter fallback: monthly-revenue summary
    (t187ap05_L / mopsfin_t187ap05_O) and income-statement summary
    (t187ap06_* industry formats) carry only the latest period and
    an 出表日期 (summary generation date, NOT each company's filing
    date on MOPS). Markers use that date, labelled 彙總出表, and
    enrich_events keeps the earliest date seen per period, so each
    new month/quarter is pinned near its first summary release.
    MOPS itself (mops.twse.com.tw) has per-company filing dates but
    no bulk API and blocks heavy automated querying; not scraped.
    """
    events = {}

    def add(code, date, typ, label):
        if code and date:
            events.setdefault(code, []).append(
                {"date": date, "type": typ, "label": label})

    try:
        for r in fetch_json(
                "https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL"):
            add(str(r.get("Code", "")).strip(), roc_to_iso(r.get("Date", "")),
                "exdiv", f"除權息（{r.get('Exdividend', '')}）")
    except Exception as e:
        print("events TWSE exdiv failed:", e, file=sys.stderr)
    try:
        for r in fetch_json(
                "https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost"):
            add(str(r.get("SecuritiesCompanyCode", "")).strip(),
                roc_to_iso(r.get("ExRrightsExDividendDate", "")),
                "exdiv", f"除權息（{r.get('ExRrightsExDividend', '')}）")
    except Exception as e:
        print("events TPEx exdiv failed:", e, file=sys.stderr)
    try:
        for r in fetch_json(
                "https://openapi.twse.com.tw/v1/announcement/punish"):
            period = str(r.get("DispositionPeriod", ""))
            start = roc_to_iso(period.split("～")[0].split("~")[0])
            add(str(r.get("Code", "")).strip(), start, "disposition",
                f"處置區間 {period}")
    except Exception as e:
        print("events TWSE punish failed:", e, file=sys.stderr)
    try:
        for r in fetch_json(
                "https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"):
            period = str(r.get("DispositionPeriod", ""))
            start = roc_to_iso(period.split("~")[0].split("～")[0])
            add(str(r.get("SecuritiesCompanyCode", "")).strip(), start,
                "disposition", f"處置區間 {period}")
    except Exception as e:
        print("events TPEx disposal failed:", e, file=sys.stderr)
    for url, code_key, subj_key in (
            ("https://openapi.twse.com.tw/v1/opendata/t187ap04_L",
             "公司代號", "主旨 "),
            ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap04_O",
             "SecuritiesCompanyCode", "主旨")):
        try:
            for r in fetch_json(url):
                subj = str(r.get(subj_key, ""))
                code = str(r.get(code_key, "")).strip()
                date = roc_to_iso(r.get("發言日期", ""))
                if "法人說明會" in subj or "法說會" in subj:
                    add(code, date, "conf", "法說會公告")
                elif ("營業收入" in subj or "月營收" in subj) and \
                        "公告" in subj:
                    add(code, date, "revenue", "月營收公告（重大訊息）")
                elif ("財務報告" in subj or "財報" in subj) and \
                        ("董事會" in subj or "通過" in subj or
                         "公告" in subj):
                    add(code, date, "quarter", "季財報公告（重大訊息）")
        except Exception as e:
            print("events conf failed:", url, e, file=sys.stderr)
    # Monthly revenue summary (latest month only, 出表日期=summary date)
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"):
        try:
            for r in fetch_json(url):
                ym = str(r.get("資料年月", "")).strip()
                date = roc_to_iso(r.get("出表日期", ""))
                if len(ym) == 5 and ym.isdigit() and date:
                    # Only pin near the filing window (deadline: 10th
                    # of next month); a stale snapshot date would
                    # misplace the marker.
                    y, m = int(ym[:3]) + 1911, int(ym[3:])
                    deadline = datetime(y + (m == 12), m % 12 + 1, 10)
                    if abs((datetime.fromisoformat(date) -
                            deadline).days) <= 10:
                        add(str(r.get("公司代號", "")).strip(), date,
                            "revenue",
                            f"{y}-{ym[3:]}月營收公告（彙總出表）")
        except Exception as e:
            print("events revenue failed:", url, e, file=sys.stderr)
    # Quarterly income-statement summaries by industry format
    for suffix in ("ci", "basi", "fh", "ins", "bd", "mim"):
        for url in (
                f"https://openapi.twse.com.tw/v1/opendata/"
                f"t187ap06_L_{suffix}",
                f"https://www.tpex.org.tw/openapi/v1/"
                f"mopsfin_t187ap06_O_{suffix}"):
            try:
                for r in fetch_json(url):
                    code = str(r.get("公司代號") or
                               r.get("SecuritiesCompanyCode") or ""
                               ).strip()
                    year = str(r.get("年度") or r.get("Year") or ""
                               ).strip()
                    season = str(r.get("季別") or r.get("Season") or ""
                                 ).strip()
                    date = roc_to_iso(r.get("出表日期") or
                                      r.get("Date") or "")
                    if code and year.isdigit() and season.isdigit() \
                            and date:
                        # Filing deadlines Q1 5/15, Q2 8/14, Q3 11/14,
                        # Q4 next 3/31; only pin snapshots near then.
                        y = int(year) + 1911
                        dl = {1: (y, 5, 15), 2: (y, 8, 14),
                              3: (y, 11, 14), 4: (y + 1, 3, 31)}
                        deadline = datetime(*dl[int(season)])
                        if abs((datetime.fromisoformat(date) -
                                deadline).days) <= 14:
                            add(code, date, "quarter",
                                f"{y}Q{season}財報公告（彙總出表）")
            except Exception as e:
                print("events quarter failed:", url, e, file=sys.stderr)
    return events


def enrich_events(details, old_details):
    """Merge freshly fetched events with previously accumulated ones."""
    fresh = fetch_events()
    cutoff = (datetime.now(TPE) - timedelta(days=400)).strftime("%Y-%m-%d")
    n = 0
    for code, d in details.items():
        merged = {}
        for ev in (old_details.get(code, {}).get("events") or []) + \
                fresh.get(code, []):
            if ev.get("date", "") < cutoff:
                continue
            # Revenue/quarter summary markers: one per period label,
            # keep the earliest 出表日期 seen (file regenerates daily).
            if ev["type"] in ("revenue", "quarter") and \
                    "彙總出表" in ev.get("label", ""):
                key = (ev["type"], ev["label"])
                if key not in merged or \
                        ev["date"] < merged[key]["date"]:
                    merged[key] = ev
            else:
                merged[(ev["date"], ev["type"], ev.get("label", ""))] = ev
        if merged:
            d["events"] = sorted(merged.values(), key=lambda e: e["date"])
            n += len(d["events"])
    print(f"events: {n} markers across details "
          f"(fresh codes {len(fresh)})")



# ---------------------------------------------------------- 籌碼摘要
def _margin_snapshot(iso):
    """{code: margin dict} for one date, TWSE + TPEx official."""
    out = {}
    dc = iso.replace("-", "")
    try:
        d = fetch_json("https://www.twse.com.tw/exchangeReport/MI_MARGN"
                       f"?response=json&date={dc}&selectType=ALL")
        if d.get("stat") == "OK":
            for table in d.get("tables", []):
                fields = table.get("fields") or []
                if "代號" not in fields or fields.count("今日餘額") < 2:
                    continue
                idx = {f: i for i, f in enumerate(fields)}
                today = [i for i, f in enumerate(fields) if f == "今日餘額"]
                limits = [i for i, f in enumerate(fields)
                          if "限額" in f]
                for r in table.get("data", []):
                    bal, short = num(r[today[0]]), num(r[today[1]])
                    lim = num(r[limits[0]]) if limits else None
                    if bal is None:
                        continue
                    out[str(r[idx["代號"]]).strip()] = {
                        "date": iso, "balanceLots": round(bal),
                        "limitLots": round(lim) if lim else None,
                        "usePct": round(bal / lim * 100, 2) if lim else None,
                        "shortBalanceLots": round(short)
                        if short is not None else None,
                        "shortRatioPct": round(short / bal * 100, 2)
                        if short is not None and bal else None}
    except Exception as e:
        print(f"chips TWSE margin {iso} failed:", e, file=sys.stderr)
    try:
        d = fetch_json("https://www.tpex.org.tw/web/stock/margin_trading/"
                       "margin_balance/margin_bal_result.php?l=zh-tw&o=json&d="
                       + _roc_slash(iso))
        for table in d.get("tables", []):
            fields = table.get("fields") or []
            if "資餘額" not in fields:
                continue
            idx = {f: i for i, f in enumerate(fields)}
            for r in table.get("data", []):
                code = str(r[0]).strip()
                if code in out:
                    continue
                bal = num(r[idx["資餘額"]])
                if bal is None:
                    continue
                lim = num(r[idx["資限額"]]) if "資限額" in idx else None
                short = num(r[idx["券餘額"]]) if "券餘額" in idx else None
                use = num(r[idx["資使用率(%)"]]) \
                    if "資使用率(%)" in idx else None
                out[code] = {
                    "date": iso, "balanceLots": round(bal),
                    "limitLots": round(lim) if lim else None,
                    "usePct": round(use, 2) if use is not None else
                    (round(bal / lim * 100, 2) if lim else None),
                    "shortBalanceLots": round(short)
                    if short is not None else None,
                    "shortRatioPct": round(short / bal * 100, 2)
                    if short is not None and bal else None}
    except Exception as e:
        print(f"chips TPEx margin {iso} failed:", e, file=sys.stderr)
    return out


def _tdcc_big_holders():
    """{code: {date, bigHolderPct}} from TDCC 集保戶股權分散表 CSV.

    Tier 15 = holders of 1,000,001+ shares (>1,000張, 千張大戶);
    pct is 占集保庫存數比例%. Only the latest week is published, so
    week-over-week change is accumulated across runs by the caller.
    """
    import csv
    import io
    req = urllib.request.Request(
        "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5", headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        text = r.read().decode("utf-8-sig", "replace")
    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        if str(row.get("持股分級", "")).strip() != "15":
            continue
        code = str(row.get("證券代號", "")).strip()
        pct = num(row.get("占集保庫存數比例%"))
        raw = str(row.get("資料日期", "")).strip()
        date = (f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
                if len(raw) == 8 and raw.isdigit() else roc_to_iso(raw))
        if code and pct is not None and date:
            out[code] = {"date": date, "bigHolderPct": round(pct, 2)}
    return out


def enrich_chips(details, old_details):
    """籌碼摘要 per stock: 三大法人近5日買賣超累計、融資使用率/券資比、
    千張大戶持股比例. Embedded into detail stocks and also written to
    chips.json for every listed/OTC stock (lazy-loaded by search).
    Sources are all-market official feeds, so coverage is not limited
    to detail stocks. Failures keep previous values, never fabricate.
    """
    # Trading dates from detail bars (fallback: recent weekdays).
    dates = sorted({b[0] for d in details.values()
                    for b in (d.get("bars") or [])})
    if not dates:
        day, dates = datetime.now(TPE), []
        while len(dates) < 8:
            if day.weekday() < 5:
                dates.append(day.strftime("%Y-%m-%d"))
            day -= timedelta(days=1)
        dates.reverse()
    recent = dates[-8:]

    # Institutional net lots for recent days (all-market per day).
    from concurrent.futures import ThreadPoolExecutor

    def inst_one(iso):
        dc = iso.replace("-", "")
        merged = {}
        for fn, arg in ((_twse_inst_day, dc), (_tpex_inst_day, iso)):
            try:
                for code, v in fn(arg).items():
                    merged.setdefault(code, v)
            except Exception as e:
                print(f"chips inst {iso} {fn.__name__} failed:", e,
                      file=sys.stderr)
        return iso, merged

    inst_days = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for iso, merged in ex.map(inst_one, recent):
            if merged:
                inst_days[iso] = merged

    # Margin snapshot: latest date with data, per-source fallback.
    margin = {}
    for iso in reversed(recent[-4:]):
        for code, v in _margin_snapshot(iso).items():
            margin.setdefault(code, v)
        if len(margin) > 1500:
            break

    try:
        tdcc = _tdcc_big_holders()
    except Exception as e:
        print("chips TDCC failed:", e, file=sys.stderr)
        tdcc = {}

    # Previous chips (for TDCC week change + failure fallback).
    old_chips = {}
    try:
        with open(CHIPS_PATH, encoding="utf-8") as f:
            old_chips = json.load(f).get("stocks", {})
    except Exception:
        pass
    for code, d in old_details.items():
        if d.get("chips"):
            old_chips.setdefault(code, d["chips"])

    codes = set(margin) | set(tdcc) | set(details)
    for merged in inst_days.values():
        codes |= set(merged)
    codes = {c for c in codes if len(c) == 4 and c.isdigit()}
    try:  # keep chips.json to the searchable universe (+ details)
        with open(SEARCH_PATH, encoding="utf-8") as f:
            universe = {r[0] for r in json.load(f).get("stocks", [])}
        if universe:
            codes &= universe | set(details)
    except Exception:
        pass

    stocks = {}
    for code in sorted(codes):
        recs = [(iso, inst_days[iso][code]) for iso in sorted(inst_days)
                if code in inst_days[iso]][-5:]
        inst5 = None
        if recs:
            f = sum(v[0] for _, v in recs)
            t = sum(v[1] for _, v in recs)
            dl = sum(v[2] for _, v in recs)
            inst5 = {"foreign": round(f), "trust": round(t),
                     "dealer": round(dl), "total": round(f + t + dl),
                     "from": recs[0][0], "to": recs[-1][0],
                     "days": len(recs)}
        td = tdcc.get(code)
        if td:
            prev = (old_chips.get(code) or {}).get("tdcc") or {}
            if prev.get("date") and prev["date"] < td["date"] \
                    and prev.get("bigHolderPct") is not None:
                td = {**td, "prevDate": prev["date"],
                      "prevPct": prev["bigHolderPct"],
                      "changePctPt": round(
                          td["bigHolderPct"] - prev["bigHolderPct"], 2)}
            elif prev.get("date") == td["date"]:
                td = {**td, **{k: prev[k] for k in
                               ("prevDate", "prevPct", "changePctPt")
                               if k in prev}}
        inst_daily = [{"date": iso, "foreign": round(v[0]),
                       "trust": round(v[1]), "dealer": round(v[2]),
                       "total": round(v[0] + v[1] + v[2])}
                      for iso, v in recs] or None
        entry = {"inst5": inst5, "instDaily": inst_daily,
                 "margin": margin.get(code), "tdcc": td}
        if not any(entry.values()):
            entry = old_chips.get(code)
            if not entry:
                continue
        else:
            # Fill any missing piece from previous run.
            old_e = old_chips.get(code) or {}
            for k in entry:
                if entry[k] is None and old_e.get(k):
                    entry[k] = old_e[k]
        stocks[code] = entry

    with open(CHIPS_PATH, "w", encoding="utf-8") as f:
        json.dump({"generatedAt": datetime.now(TPE).isoformat(),
                   "stocks": stocks}, f, ensure_ascii=False,
                   separators=(",", ":"))
    n_inst = sum(1 for v in stocks.values() if v.get("inst5"))
    n_mg = sum(1 for v in stocks.values() if v.get("margin"))
    n_td = sum(1 for v in stocks.values() if v.get("tdcc"))
    det = [c for c in details if c in stocks]
    for code in det:
        details[code]["chips"] = stocks[code]
    print(f"chips: {len(stocks)} stocks (inst5 {n_inst}, margin {n_mg}, "
          f"tdcc {n_td}); embedded in {len(det)}/{len(details)} details; "
          f"inst days {sorted(inst_days)}")
    return stocks


# -------------------------------------------------------------------- main
# ------------------------------------------------------------------ search
def _shard_path(digit):
    return os.path.join(HERE, f"search-bars-{digit}.json")


def _monthly_shard_path(digit):
    return os.path.join(HERE, f"search-monthly-{digit}.json")


def _weekly_shard_path(digit):
    return os.path.join(HERE, f"search-weekly-{digit}.json")


def _period_key(kind, date_str):
    return date_str[:7] if kind == "monthly" else _monday(date_str)


def build_search_period(universe, stored_daily, date, kind):
    """Emit search-<kind>-<digit>.json shards (monthly ~60 bars / weekly
    ~156 bars): compact [open, high, low, close, volumeLots] aligned to
    a shared dates array. Backfilled once from Yahoo (5y/1mo, 3y/1wk);
    afterwards the latest two periods are recomputed from stored daily
    bars each run, and short-history stocks are retried at most monthly
    (backfillDate). Frontend lazy-loads one shard only when that period
    is opened on a searched stock."""
    is_month = kind == "monthly"
    keep = MONTHLY_BARS if is_month else WEEKLY_BARS
    min_full = 55 if is_month else 140
    path_fn = _monthly_shard_path if is_month else _weekly_shard_path
    fetch_fn = yahoo_monthly if is_month else yahoo_weekly
    stored = {}       # code -> {period_key: bar}
    backfill_date = {}
    for digit in "0123456789":
        try:
            with open(path_fn(digit), encoding="utf-8") as f:
                shard = json.load(f)
            dates = shard.get("dates", [])
            backfill_date[digit] = shard.get("backfillDate", "")
            for code, bars in (shard.get("bars") or {}).items():
                stored[code] = {_period_key(kind, d): b
                                for d, b in zip(dates, bars) if b}
        except Exception:
            pass
    today = datetime.strptime(date, "%Y-%m-%d").date()
    def _stale(digit):
        bd = backfill_date.get(digit, "")
        if not bd:
            return True
        try:
            return (today - datetime.strptime(bd, "%Y-%m-%d").date()).days >= 30
        except Exception:
            return True
    todo = [c for c in universe
            if len(stored.get(c, {})) < min_full and _stale(c[0])]
    if todo:
        print(f"search {kind} backfill {len(todo)} stocks from Yahoo")
        from concurrent.futures import ThreadPoolExecutor

        def one(code):
            r = universe[code]
            sym = code + (".TWO" if r["market"] == "上櫃" else ".TW")
            for attempt in range(2):
                try:
                    bars = fetch_fn(sym, volume_div=1000)
                    return code, {_period_key(kind, b[0]): b[1:]
                                  for b in bars}
                except Exception:
                    if attempt == 0:
                        time.sleep(2)
            return code, {}

        with ThreadPoolExecutor(max_workers=8) as ex:
            for code, bars in ex.map(one, todo):
                if bars:
                    merged = dict(bars)
                    merged.update(stored.get(code, {}))
                    stored[code] = merged
        for digit in {c[0] for c in todo}:
            backfill_date[digit] = date
    # Recompute latest two periods from stored daily bars (finalizes the
    # previous period, refreshes the in-progress one with official data).
    for code in universe:
        daily = stored_daily.get(code, {})
        if not daily:
            continue
        periods = sorted({_period_key(kind, d) for d in daily})[-2:]
        cur = stored.setdefault(code, {})
        for period in periods:
            pd = [daily[d] for d in sorted(daily)
                  if _period_key(kind, d) == period]
            if pd:
                cur[period] = [pd[0][0], max(b[1] for b in pd),
                               min(b[2] for b in pd), pd[-1][3],
                               int(sum(b[4] or 0 for b in pd))]
    all_keys = sorted({k for c in universe for k in stored.get(c, {})})
    all_keys = all_keys[-keep:]
    all_dates = [(k + "-01") if is_month else k for k in all_keys]
    total = 0
    for digit in "0123456789":
        bars = {c: [stored.get(c, {}).get(k) for k in all_keys]
                for c in sorted(universe) if c[0] == digit}
        if not bars:
            continue
        with open(path_fn(digit), "w", encoding="utf-8") as f:
            json.dump({"dates": all_dates, "bars": bars,
                       "backfillDate": backfill_date.get(digit, date)}, f,
                      ensure_ascii=False, separators=(",", ":"))
        total += os.path.getsize(path_fn(digit))
    have = sum(1 for c in universe if len(stored.get(c, {})) >= min_full)
    have_min = sum(1 for c in universe if len(stored.get(c, {})) >= 12)
    print(f"search {kind} {len(universe)} stocks, >={min_full} for {have}, "
          f">=12 for {have_min}, shards {total/1e6:.2f}MB, "
          f"dates {all_dates[0]}..{all_dates[-1]}")

def build_search(rows, date):
    """Emit search.json (all listed/OTC 4-digit stocks incl. ETFs like
    0050) plus search-bars-<first digit>.json shards with compact
    6-month daily bars [open, high, low, close, volumeLots] aligned to
    a shared dates array (null = no bar that day). History is backfilled
    from Yahoo only for stocks with no/short stored history; afterwards
    each run just appends the official daily bar, so recurring Actions
    runs stay cheap. The frontend lazy-loads the index on first search
    focus and one shard when a stock is opened."""
    universe = {}
    for r in rows:
        code = r["code"]
        if len(code) == 4 and code.isdigit() and code not in universe:
            universe[code] = r
    if not universe:
        return
    # Load previously stored bars: code -> {date: bar}
    stored = {}
    for digit in "0123456789":
        try:
            with open(_shard_path(digit), encoding="utf-8") as f:
                shard = json.load(f)
            dates = shard.get("dates", [])
            for code, bars in (shard.get("bars") or {}).items():
                stored[code] = {d: b for d, b in zip(dates, bars) if b}
        except Exception:
            pass
    # Backfill stocks with little/no history from Yahoo (one-time cost;
    # new listings and IPOs with genuinely short history retry cheaply).
    todo = [c for c in universe if len(stored.get(c, {})) < 260]
    if todo:
        print(f"search backfill {len(todo)} stocks from Yahoo")
        from concurrent.futures import ThreadPoolExecutor

        def one(code):
            r = universe[code]
            sym = code + (".TWO" if r["market"] == "上櫃" else ".TW")
            for attempt in range(2):
                try:
                    chart = yahoo_chart(sym, "2y", "1d")
                    if chart and chart["bars"]:
                        return code, {b[0]: [b[1], b[2], b[3], b[4],
                                              round(b[5] / 1000)]
                                      for b in chart["bars"]}
                    return code, {}
                except Exception:
                    if attempt == 0:
                        time.sleep(2)
            return code, {}

        with ThreadPoolExecutor(max_workers=8) as ex:
            for code, bars in ex.map(one, todo):
                if bars:
                    merged = dict(bars)
                    merged.update(stored.get(code, {}))
                    stored[code] = merged
    # Append/overwrite today's official bar.
    for code, r in universe.items():
        o = r.get("open") or r["close"]
        h = r.get("high") or r["close"]
        lo = r.get("low") or r["close"]
        stored.setdefault(code, {})[date] = [
            round(o, 2), round(h, 2), round(lo, 2), round(r["close"], 2),
            round(r.get("volumeLots") or 0)]
    all_dates = sorted({d for c in universe for d in stored.get(c, {})})
    all_dates = all_dates[-HIST_BARS:]
    index = {
        "generatedAt": datetime.now(TPE).isoformat(),
        "date": date,
        "stocks": [[c, r["name"], r["market"], round(r["close"], 2),
                    round(r["changePct"], 2)
                    if r.get("changePct") is not None else None]
                   for c, r in sorted(universe.items())],
    }
    with open(SEARCH_PATH, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))
    total = 0
    for digit in "0123456789":
        bars = {c: [stored.get(c, {}).get(d) for d in all_dates]
                for c in sorted(universe) if c[0] == digit}
        if not bars:
            continue
        with open(_shard_path(digit), "w", encoding="utf-8") as f:
            json.dump({"dates": all_dates, "bars": bars}, f,
                      ensure_ascii=False, separators=(",", ":"))
        total += os.path.getsize(_shard_path(digit))
    have = sum(1 for c in universe if len(stored.get(c, {})) >= 20)
    print(f"search index {len(universe)} stocks, bars>={20}d for {have}, "
          f"shards {total/1e6:.2f}MB, dates {all_dates[0]}..{all_dates[-1]}")
    for _kind in ("monthly", "weekly"):
        try:
            build_search_period(universe, stored, date, _kind)
        except Exception as e:
            print(f"search {_kind} failed:", e, file=sys.stderr)
    try:
        build_compare(universe, stored, all_dates, date)
    except Exception as e:
        print("compare failed:", e, file=sys.stderr)


# --------------------------------------------------------- 走勢比較 compare
# Industry classification (TWSE/TPEx unified codes) -> display name.
# Official TWSE sector index is "<name>類指數" for most industries;
# 綜合/文化創意/農業科技/電子商務/存託憑證 have no official sector
# index, so those fall back to an equal-weighted peer average computed
# from stored daily closes (labelled 類股平均 in the UI).
INDUSTRY_NAMES = {
    "01": "水泥", "02": "食品", "03": "塑膠", "04": "紡織纖維",
    "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙",
    "10": "鋼鐵", "11": "橡膠", "12": "汽車", "14": "建材營造",
    "15": "航運", "16": "觀光餐旅", "17": "金融保險", "18": "貿易百貨",
    "19": "綜合", "20": "其他", "21": "化學", "22": "生技醫療",
    "23": "油電燃氣", "24": "半導體", "25": "電腦及週邊設備",
    "26": "光電", "27": "通信網路", "28": "電子零組件", "29": "電子通路",
    "30": "資訊服務", "31": "其他電子", "32": "文化創意",
    "33": "農業科技", "34": "電子商務", "35": "綠能環保",
    "36": "數位雲端", "37": "運動休閒", "38": "居家生活",
    "91": "存託憑證",
}
INDUSTRY_NO_INDEX = {"19", "32", "33", "34", "91"}


def _industry_index_name(code):
    if code in INDUSTRY_NO_INDEX or code not in INDUSTRY_NAMES:
        return None
    return INDUSTRY_NAMES[code] + "類指數"


def fetch_industry_map(old_map):
    """{code: industryCode} from TWSE/TPEx company basic info openapi.
    Each source falls back to the previous map on failure."""
    out = dict(old_map or {})
    try:
        rows = fetch_json(
            "https://openapi.twse.com.tw/v1/opendata/t187ap03_L")
        got = {str(r.get("公司代號", "")).strip():
               str(r.get("產業別", "")).strip() for r in rows}
        got = {c: v for c, v in got.items() if c and v}
        if len(got) > 500:
            out.update(got)
    except Exception as e:
        print("industry TWSE failed:", e, file=sys.stderr)
    try:
        rows = fetch_json(
            "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O")
        got = {str(r.get("SecuritiesCompanyCode", "")).strip():
               str(r.get("SecuritiesIndustryCode", "")).strip()
               for r in rows}
        got = {c: v for c, v in got.items() if c and v}
        if len(got) > 300:
            out.update(got)
    except Exception as e:
        print("industry TPEx failed:", e, file=sys.stderr)
    return out


def _twse_sector_day(iso):
    """{indexName: value} for one date (TWSE MI_INDEX type=IND:
    發行量加權股價指數 + all sector indices)."""
    url = ("https://www.twse.com.tw/exchangeReport/MI_INDEX"
           f"?response=json&date={iso.replace('-', '')}&type=IND")
    d = fetch_json(url)
    out = {}
    for table in d.get("tables", [])[:1]:
        for r in table.get("data", []):
            v = num(r[1]) if len(r) > 1 else None
            if v is not None:
                out[str(r[0]).strip()] = v
    return out


def _peer_average_series(codes, stored, all_dates):
    """Equal-weighted chained index (start 100) of peer daily closes."""
    level, series = 100.0, []
    for i, d in enumerate(all_dates):
        if i:
            prev = all_dates[i - 1]
            rets = []
            for c in codes:
                cur = (stored.get(c) or {}).get(d)
                old = (stored.get(c) or {}).get(prev)
                if cur and old and old[3]:
                    rets.append(cur[3] / old[3] - 1)
            if rets:
                level *= 1 + sum(rets) / len(rets)
        series.append(round(level, 2))
    return series


def build_compare(universe, stored, all_dates, date):
    """Emit compare.json for the 走勢比較 section: TAIEX + official TWSE
    sector-index history aligned to all_dates (fetched per missing date
    from MI_INDEX IND; first run backfills ~300 dates, later runs only
    append the new trading day), industry map for every searchable
    stock, and peer-average series for industries without an official
    sector index. Frontend lazy-loads it when a detail page opens."""
    old = {}
    try:
        with open(COMPARE_PATH, encoding="utf-8") as f:
            old = json.load(f)
    except Exception:
        pass
    # Rebuild {indexName: {date: value}} from the previous file.
    hist = {}
    old_dates = old.get("dates") or []
    for name, vals in (old.get("sectors") or {}).items():
        hist[name] = {d: v for d, v in zip(old_dates, vals) if v}
    hist["發行量加權股價指數"] = {
        d: v for d, v in zip(old_dates, old.get("taiex") or []) if v}
    missing = [d for d in all_dates
               if d not in hist["發行量加權股價指數"]]
    if missing:
        print(f"compare sector-index backfill {len(missing)} dates")
        from concurrent.futures import ThreadPoolExecutor

        def one(iso):
            for attempt in range(2):
                try:
                    return iso, _twse_sector_day(iso)
                except Exception:
                    if attempt == 0:
                        time.sleep(2)
            return iso, {}

        with ThreadPoolExecutor(max_workers=4) as ex:
            for iso, vals in ex.map(one, missing):
                for name, v in vals.items():
                    hist.setdefault(name, {})[iso] = v
    ind_map = fetch_industry_map(
        {c: v[0] for c, v in (old.get("industry") or {}).items()})
    industry = {}
    for code in sorted(universe):
        ic = ind_map.get(code)
        if ic and ic in INDUSTRY_NAMES:
            industry[code] = [ic, INDUSTRY_NAMES[ic],
                              _industry_index_name(ic)]
    # Peer-average fallback for industries with no official index.
    peer = {}
    by_ind = {}
    for code, (ic, _name, idx_name) in industry.items():
        if idx_name is None:
            by_ind.setdefault(ic, []).append(code)
    for ic, codes in sorted(by_ind.items()):
        if len(codes) >= 2:
            peer[ic] = _peer_average_series(codes, stored, all_dates)
    wanted = {v[2] for v in industry.values() if v[2]}
    sectors = {name: [hist.get(name, {}).get(d) for d in all_dates]
               for name in sorted(wanted)}
    now_iso = datetime.now(TPE).isoformat()
    out = {
        "generatedAt": now_iso,
        "date": date,
        "dates": all_dates,
        "taiex": [hist["發行量加權股價指數"].get(d) for d in all_dates],
        "sectors": sectors,
        "peer": peer,
        "peerCounts": {ic: len(c) for ic, c in by_ind.items()},
        "industry": industry,
    }
    with open(COMPARE_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    have_taiex = sum(1 for v in out["taiex"] if v)
    have_sector = sum(1 for vals in sectors.values()
                      if sum(1 for v in vals if v) >= len(all_dates) * 0.9)
    print(f"compare: industry {len(industry)}/{len(universe)} stocks, "
          f"taiex {have_taiex}/{len(all_dates)} dates, sector indices "
          f"{have_sector}/{len(sectors)} near-full, peer fallback "
          f"{ {ic: len(c) for ic, c in by_ind.items()} }, "
          f"{os.path.getsize(COMPARE_PATH)/1e6:.2f}MB")


# --- 國安基金追蹤 (National Stabilization Fund) ---------------------------
# Official holdings/trades are NOT disclosed during an intervention; they are
# published only after the exit decision. The TWSE broker daily report (BSR)
# that would allow 八大公股券商分點 estimation is captcha-gated, one stock at
# a time, and marked 不得逕自散布, so it is not automatable at scale for a
# public site. build_nsf therefore emits: official status, media estimates
# (labelled), a media-events timeline, the branch watchlist, past-round
# performance, and the 八大行庫 top-10 estimate with a per-stock event
# ledger (build_nsf_estimate, reference only).
NSF_BRANCHES = [  # 八大公股券商 (TWSE broker codes, head offices)
    {"code": "1040", "name": "臺銀證券", "bank": "臺灣銀行"},
    {"code": "1030", "name": "土銀", "bank": "土地銀行"},
    {"code": "1020", "name": "合庫", "bank": "合作金庫"},
    {"code": "5380", "name": "第一金", "bank": "第一銀行"},
    {"code": "9300", "name": "華南永昌", "bank": "華南銀行"},
    {"code": "1230", "name": "彰銀", "bank": "彰化銀行"},
    {"code": "7000", "name": "兆豐", "bank": "兆豐銀行"},
    {"code": "1110", "name": "台灣企銀", "bank": "臺灣中小企業銀行"},
]
NSF_HISTORY = [  # round, period, event, deployed億, pnl億, note
    [1, "2000/03/16–03/20", "首次政黨輪替", 542, -500, "媒體整理"],
    [2, "2000/10/03–11/15", "網路泡沫／核四停建", 1227, 226, "媒體整理"],
    [3, "2004/05/20–06/01", "319槍擊案", 16, 35, "媒體整理"],
    [4, "2008/09/18–12/17", "金融海嘯", 600, 319.23, "媒體整理"],
    [5, "2011/12/21–2012/04/20", "歐債危機", 429.66, 35, "財政部附件（淨利35億餘）"],
    [6, "2015/08/26–2016/04/12", "人民幣貶值", 196.58, 12.11, "財政部附件"],
    [7, "2020/03/20–10/12", "COVID-19疫情", 7.57, 2.58, "財政部附件"],
    [8, "2022/07/13–2023/04/13", "通膨升息", 545.08, 112.96, "財政部附件（淨利）"],
    [9, "2025/04/09–2026/01/12", "美國對等關稅", 122.5, 99.32, "財政部結算；2026/05/06全數出清"],
]
NSF_TIMELINE = [  # date, kind(official/media/branch), text
    ["2026-11-06", "official", "管理委員會決議授權第10次護盤（盤後宣布）"],
    ["2026-11-16", "media", "媒體觀察：明顯點火加碼"],
    ["2026-11-20", "branch", "八大行庫分點統計：11/16–11/20連5日買超合計約1,159億元（分點含一般客戶委託，不等於國安基金）"],
    ["2026-11-25", "media", "媒體觀察：11/25–11/27火力全開，25日買進台積電逾2萬張、力守2,000元"],
    ["2026-12-08", "media", "媒體估計：累計動用近2,000億元，其中台積電約1,600億元（非官方數字）"],
    ["2026-12-11", "branch", "八大行庫分點統計：連6日買超合計約702億元，12/11單日買超約189億元（分點統計，非國安基金官方）"],
]


def load_taiex_pct():
    """{date: TAIEX daily change %} from compare.json (official TWSE
    發行量加權股價指數 closes, built by build_compare earlier in the run).
    A date gets a value only when both it and the previous trading date
    in the series have closes, so a missing index day never produces a
    multi-day change mislabelled as a daily one."""
    try:
        with open(COMPARE_PATH, encoding="utf-8") as f:
            cmp_data = json.load(f)
    except Exception as e:
        print("nsf taiex pct unavailable:", e, file=sys.stderr)
        return {}
    dates = cmp_data.get("dates") or []
    vals = cmp_data.get("taiex") or []
    out = {}
    for i in range(1, min(len(dates), len(vals))):
        if vals[i] and vals[i - 1]:
            out[dates[i]] = round((vals[i] / vals[i - 1] - 1) * 100, 2)
    return out


def fetch_bfi82u_day(iso):
    """TWSE BFI82U （上市三大法人買賣金額） for one day -> net 億 dict.
    外資 = 外資及陸資（不含外資自營商）+ 外資自營商；
    自營 = 自行買賣 + 避險. Listed market only (no OTC)."""
    d = fetch_json("https://www.twse.com.tw/fund/BFI82U"
                   f"?response=json&dayDate={iso.replace('-', '')}&type=day")
    net = {}
    for r in d.get("data", []):
        v = num(r[3])
        if v is not None:
            net[str(r[0]).strip()] = v / 1e8
    if not net:
        return None
    foreign = (net.get("外資及陸資(不含外資自營商)", 0)
               + net.get("外資自營商", 0))
    dealer = net.get("自營商(自行買賣)", 0) + net.get("自營商(避險)", 0)
    return {"foreignYi": round(foreign, 2),
            "trustYi": round(net.get("投信", 0), 2),
            "dealerYi": round(dealer, 2)}


def load_institutional(seed, seed_path, dates):
    """{date: {foreignYi, trustYi, dealerYi}} for seed dates, cached in
    nsf-seed.json under "institutional"; only missing dates are fetched
    from TWSE BFI82U and written back to the seed."""
    cache = seed.setdefault("institutional", {})
    changed = False
    for iso in dates:
        if iso not in cache:
            try:
                vals = fetch_bfi82u_day(iso)
            except Exception as e:
                print(f"nsf BFI82U {iso} failed:", e, file=sys.stderr)
                vals = None
            if vals:
                cache[iso] = vals
                changed = True
            time.sleep(0.3)
    if changed:
        try:
            with open(seed_path, "w", encoding="utf-8") as f:
                json.dump(seed, f, ensure_ascii=False, indent=1)
        except Exception as e:
            print("nsf seed cache write failed:", e, file=sys.stderr)
    return cache


def build_nsf_estimate(details):
    """八大行庫日報前10名彙總推估 (reference only).

    Seed: nsf-seed.json, manually compiled from public CubeLV 八大行庫日報
    share pages (facts only, source attributed). CubeLV terms prohibit
    automated mass access, so new issues are appended to the seed manually;
    this function only re-aggregates and reprices with daily closes.
    Only each day's top-10 buy/sell names are counted, and branch flow
    includes ordinary client orders -- NOT National Stabilization Fund trades.
    """
    seed_path = os.path.join(HERE, "nsf-seed.json")
    try:
        with open(seed_path, encoding="utf-8") as f:
            seed = json.load(f)
    except Exception as e:
        print("nsf seed missing:", e, file=sys.stderr)
        return None
    taiex_pct = load_taiex_pct()
    inst = load_institutional(seed, seed_path,
                              [d["date"] for d in seed.get("days", [])])
    hold, daily = {}, []
    for day in seed.get("days", []):
        for code, name, lots, amt_wan in day.get("buys", []) + day.get("sells", []):
            h = hold.setdefault(code, {"code": code, "name": name, "lots": 0.0,
                                       "costWan": 0.0, "realizedWan": 0.0,
                                       "buyLots": 0.0, "buyWan": 0.0,
                                       "sellLots": 0.0, "sellWan": 0.0,
                                       "coveredSellLots": 0.0, "events": []})
            ev = {"date": day["date"],
                  "side": "buy" if lots > 0 else "sell",
                  "lots": round(abs(lots)),
                  "amountYi": round(abs(amt_wan) / 10000, 3),
                  "price": (round(abs(amt_wan) * 10 / abs(lots), 2)
                            if lots else None),
                  "taiexPct": taiex_pct.get(day["date"]),
                  "foreignYi": (inst.get(day["date"]) or {}).get("foreignYi"),
                  "trustYi": (inst.get(day["date"]) or {}).get("trustYi"),
                  "dealerYi": (inst.get(day["date"]) or {}).get("dealerYi"),
                  "bankYi": day.get("totalYi"),
                  "realizedYi": None, "uncoveredLots": 0}
            if lots > 0:
                h["lots"] += lots
                h["costWan"] += amt_wan
                h["buyLots"] += lots
                h["buyWan"] += amt_wan
            elif lots < 0:
                sell, proceeds = -lots, -amt_wan
                h["sellLots"] += sell
                h["sellWan"] += proceeds
                if h["lots"] > 0:
                    avg = h["costWan"] / h["lots"]
                    covered = min(sell, h["lots"])
                    realized = proceeds * covered / sell - avg * covered
                    h["realizedWan"] += realized
                    h["costWan"] -= avg * covered
                    h["lots"] -= covered
                    h["coveredSellLots"] += covered
                    ev["realizedYi"] = round(realized / 10000, 3)
                    ev["uncoveredLots"] = round(sell - covered)
                    if h["lots"] < 1e-9:
                        h["lots"] = h["costWan"] = 0.0
                else:
                    # 賣超超過推估庫存：視為原有持股，不計已實現
                    ev["uncoveredLots"] = round(sell)
            h["events"].append(ev)
        b = day.get("buys") or [None]
        s = day.get("sells") or [None]

        def top_rows(rows):
            return [{"rank": i + 1, "code": r[0], "name": r[1],
                     "lots": round(r[2]),
                     "amountYi": round(r[3] / 10000, 2)}
                    for i, r in enumerate(rows or [])]

        daily.append({"date": day["date"], "totalYi": day.get("totalYi"),
                      "taiexPct": taiex_pct.get(day["date"]),
                      "foreignYi": (inst.get(day["date"]) or {}).get("foreignYi"),
                      "trustYi": (inst.get(day["date"]) or {}).get("trustYi"),
                      "dealerYi": (inst.get(day["date"]) or {}).get("dealerYi"),
                      "topBuy": ({"code": b[0][0], "name": b[0][1],
                                  "amountYi": round(b[0][3] / 10000, 2)} if b[0] else None),
                      "topSell": ({"code": s[0][0], "name": s[0][1],
                                   "amountYi": round(s[0][3] / 10000, 2)} if s[0] else None),
                      "buys": top_rows(day.get("buys")),
                      "sells": top_rows(day.get("sells"))})
    rows = [h for h in hold.values() if h["lots"] > 0]
    rows.sort(key=lambda h: -h["costWan"])
    etf_prices = seed.get("etfPrices") or {}
    # Latest official closes for every searchable stock (search.json is
    # rebuilt earlier in the run); avoids stale/no price for small rows.
    search_close = {}
    try:
        with open(SEARCH_PATH, encoding="utf-8") as f:
            for r in json.load(f).get("stocks", []):
                if len(r) >= 4 and r[3]:
                    search_close[r[0]] = r[3]
    except Exception:
        pass
    out_rows = []
    for h in rows:
        price = None
        det = (details or {}).get(h["code"]) or {}
        if det.get("price") or det.get("close"):
            price = det.get("price") or det.get("close")
        elif h["costWan"] > 10000:  # >1億: try Yahoo close
            for suffix in (".TW", ".TWO"):
                try:
                    bars = yahoo_chart(h["code"] + suffix, "5d", "1d")["bars"]
                    if bars:
                        price = bars[-1][4]
                        break
                except Exception:
                    continue
        if price is None:
            price = search_close.get(h["code"]) or etf_prices.get(h["code"])
        market_yi = round(price * h["lots"] / 100000, 2) if price else None
        out_rows.append({
            "code": h["code"], "name": h["name"], "lots": round(h["lots"]),
            "avgCost": round(h["costWan"] * 10 / h["lots"], 2),
            "costYi": round(h["costWan"] / 10000, 2),
            "price": price, "marketYi": market_yi,
            "unrealizedYi": (round(market_yi - h["costWan"] / 10000, 2)
                             if market_yi is not None else None),
            "realizedYi": round(h["realizedWan"] / 10000, 3),
            "buyLots": round(h["buyLots"]),
            "buyYi": round(h["buyWan"] / 10000, 2),
            "sellLots": round(h["sellLots"]),
            "sellYi": round(h["sellWan"] / 10000, 2),
            "coveredSellLots": round(h["coveredSellLots"]),
            "events": h["events"],
        })
    return {
        "source": seed.get("source"), "sourceUrl": seed.get("sourceUrl"),
        "from": seed.get("from"), "to": seed.get("to"),
        "daysCompiled": len(daily),
        "cumNetYi": round(sum(d["totalYi"] or 0 for d in daily), 1),
        "costYi": round(sum(r["costYi"] for r in out_rows), 1),
        # Totals cover ALL holdings rows (was top-30 only, which made
        # market/unrealized inconsistent with the all-rows cost total).
        "marketYi": round(sum(r["marketYi"] or 0 for r in out_rows), 1),
        "unrealizedYi": round(sum(r["unrealizedYi"] or 0 for r in out_rows), 2),
        "realizedYi": round(sum(h["realizedWan"] for h in hold.values()) / 10000, 3),
        "holdings": out_rows, "holdingsCount": len(out_rows),
        "daily": daily,
    }


def build_nsf(details):
    """Emit nsf.json for the 國安基金追蹤 section (see note above)."""
    out = {
        "generatedAt": datetime.now(TPE).isoformat(),
        "status": {
            "round": 10, "authorizedDate": "2026-11-06",
            "quotaYi": 5000, "borrowYi": 2000, "fundsYi": 3000,
            "mediaDeployedYi": 2000, "mediaTsmcYi": 1600,
            "mediaAsOf": "2026-12-08",
            "officialNote": "護盤期間官方不公布買進標的與金額，停止護盤後才公布成本與損益",
        },
        "estimate": build_nsf_estimate(details),
        "estimateNote": ("以公開八大行庫日報每日買超/賣超前10名彙總推估，僅供參考："
                         "只計入前10名，實際進出更大；分點含一般客戶委託，"
                         "不等於國安基金實際持股。"),
        "branches": NSF_BRANCHES,
        "timeline": [{"date": d, "kind": k, "text": t}
                     for d, k, t in NSF_TIMELINE],
        "history": [{"round": r, "period": per, "event": ev,
                     "deployedYi": dep, "pnlYi": pnl, "note": note}
                    for r, per, ev, dep, pnl, note in NSF_HISTORY],
    }
    with open(NSF_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    est = out["estimate"] or {}
    print(f"nsf: holdings {est.get('holdingsCount', 0)}, "
          f"{os.path.getsize(NSF_PATH)/1e3:.1f}KB")



def load_old():
    try:
        with open(DATA_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    old = load_old()
    now = datetime.now(TPE)
    data = {
        "generatedAt": now.isoformat(),
        "watchlist": old.get("watchlist", []),
        "market": old.get("market", {}),
        "sections": old.get("sections", {}),
        "details": old.get("details", {}),
    }

    # Find latest trading day with TWSE data (walk back up to 7 days).
    rows, date = [], None
    for back in range(0, 8):
        day = now - timedelta(days=back)
        if day.weekday() >= 5:
            continue
        try:
            d_iso, tw_rows = twse_daily(day.strftime("%Y%m%d"))
        except Exception as e:
            print("TWSE daily failed:", e, file=sys.stderr)
            continue
        if tw_rows:
            date, rows = d_iso, tw_rows
            date_compact = day.strftime("%Y%m%d")
            break
    if rows:
        try:
            tpex_date, otc_rows = tpex_daily(date)
            if tpex_date == date:
                rows += otc_rows
            else:
                print(f"TPEx date {tpex_date} != {date}, skipped",
                      file=sys.stderr)
        except Exception as e:
            print("TPEx daily failed:", e, file=sys.stderr)
        rows = enrich(rows)
        by_code = {r["code"]: r for r in rows}
        print(f"market rows {len(rows)} date {date}")

        try:
            data["sections"].update(section_volume_limit(rows, date))
        except Exception as e:
            print("volume/limit failed:", e, file=sys.stderr)
        try:
            idx_chart = yahoo_chart("^TWII", "5d", "1d")
            closes = [b[4] for b in idx_chart["bars"]]
            prev_index = closes[-2] if len(closes) >= 2 else None
            data["sections"]["contribution"] = section_contribution(
                rows, date, prev_index)
        except Exception as e:
            print("contribution failed:", e, file=sys.stderr)
        inst_ready = False
        try:
            sec = section_institutional(by_code, date_compact)
            if sec["left"] or sec["right"]:
                sec["date"] = date
                data["sections"]["inst"] = sec
                inst_ready = True
        except Exception as e:
            print("institutional failed:", e, file=sys.stderr)
        margin_ready = False
        try:
            sec = section_margin(by_code, date_compact)
            if sec["left"] or sec["right"]:
                sec["date"] = date
                data["sections"]["margin"] = sec
                margin_ready = True
        except Exception as e:
            print("margin failed:", e, file=sys.stderr)
        try:
            data["sections"]["ai"] = ai_strong(rows, date)
        except Exception as e:
            print("AI strong failed:", e, file=sys.stderr)
        # 破底反彈/高檔回檔分頁已移除（2026-12-30 用戶要求）
        data["sections"].pop("rebound", None)
        data["sections"].pop("pullback", None)
        try:
            data["market"] = build_market(rows, date, date_compact,
                                          old.get("market", {}),
                                          inst_ready, margin_ready)
        except Exception as e:
            print("market strip failed:", e, file=sys.stderr)
    else:
        by_code = {}
        print("no market rows; keeping previous sections", file=sys.stderr)

    # Watchlist quotes + history + intraday from Yahoo.
    watch = []
    inst_by_code = {}
    sec = data["sections"].get("inst", {})
    for side in ("left", "right"):
        for r in sec.get(side, []):
            inst_by_code[r["code"]] = r
    prefetch_minutes([s for s, _n, _c, _k in WATCHLIST])
    for symbol, name, code, kind in WATCHLIST:
        entry = next((w for w in data["watchlist"]
                      if w.get("symbol") == symbol), None)
        try:
            chart = yahoo_chart(symbol, "2y", "1d")
            bars = chart["bars"][-HIST_BARS:]
            last, prev = bars[-1], bars[-2]
            entry = {
                "symbol": symbol, "name": name, "code": code, "kind": kind,
                "price": last[4], "open": last[1], "high": last[2],
                "low": last[3], "prevClose": prev[4],
                "change": round(last[4] - prev[4], 2),
                "changePct": round((last[4] - prev[4]) / prev[4] * 100, 2),
                "date": last[0],
                "intraday": yahoo_intraday(symbol),
                "bars": bars,
                "monthlyBars": (yahoo_monthly(symbol, bars)
                                or (entry or {}).get("monthlyBars", [])),
                "weeklyBars": (yahoo_weekly(symbol, bars)
                               or (entry or {}).get("weeklyBars", [])),
                "minuteBars": (yahoo_minute(symbol)
                               or (entry or {}).get("minuteBars")),
                "foreignLots": (inst_by_code.get(code) or {}).get("foreignLots"),
                "trustLots": (inst_by_code.get(code) or {}).get("trustLots"),
            }
            if kind == "stock":
                apply_official_quote(entry, by_code.get(code), date)
            elif kind == "index" and rows:
                _taiex = (TWSE_MARKET_RAW.get(date_compact) or {}) \
                    .get("taiex") or {}
                if _taiex.get("value") is not None \
                        and _taiex.get("change") is not None:
                    apply_official_quote(entry, {
                        "close": _taiex["value"],
                        "change": _taiex["change"],
                        "prevClose": _taiex["value"] - _taiex["change"],
                    }, date)
        except Exception as e:
            print(f"watchlist {symbol} failed:", e, file=sys.stderr)
        if entry:
            watch.append(entry)
        time.sleep(0.02)
    if watch:
        data["watchlist"] = watch

    # Detail history + news for every code shown in rankings/watchlist.
    codes = {}
    for sec in data["sections"].values():
        for side in ("left", "right"):
            for r in sec.get(side, []):
                codes[r["code"]] = (r["name"], r["market"])
    for w in data["watchlist"]:
        if w["kind"] == "stock":
            codes[w["code"]] = (w["name"],
                                "上櫃" if w["symbol"].endswith(".TWO") else "上市")
    # Gooaye Taiwan cards also open the detail page.
    try:
        with open(GOOAYE_PATH, encoding="utf-8") as _gf:
            for c in json.load(_gf).get("cards", []):
                if c.get("market") == "TW":
                    codes.setdefault(c["symbol"], (c["name"], ""))
    except Exception as e:
        print("gooaye detail codes skipped:", e, file=sys.stderr)
    details = {}
    _detail_syms = [c + (".TWO" if m == "上櫃" else ".TW")
                    for c, (n, m) in codes.items()]
    prefetch_charts(_detail_syms, range_="2y")
    prefetch_charts(_detail_syms, range_="5y", interval="1mo")
    prefetch_charts(_detail_syms, range_="3y", interval="1wk")
    prefetch_minutes(_detail_syms)
    def _detail(item):
        code, (name, market) = item
        _out = None
        old_d = data["details"].get(code, {})
        sym = code + (".TWO" if market == "上櫃" else ".TW")
        try:
            try:
                chart = yahoo_chart(sym, "2y", "1d")
            except Exception:
                if market:
                    raise
                sym = code + ".TWO"
                market = "上櫃"
                chart = yahoo_chart(sym, "2y", "1d")
            if not market:
                market = "上市"
            bars = chart["bars"][-HIST_BARS:]
            last, prev = bars[-1], bars[-2]
            _out = {
                "code": code, "name": name, "market": market,
                "price": last[4], "open": last[1], "high": last[2],
                "low": last[3], "prevClose": prev[4],
                "change": round(last[4] - prev[4], 2),
                "changePct": round((last[4] - prev[4]) / prev[4] * 100, 2),
                "date": last[0], "bars": bars,
                "monthlyBars": (yahoo_monthly(sym, bars)
                                or old_d.get("monthlyBars", [])),
                "weeklyBars": (yahoo_weekly(sym, bars)
                               or old_d.get("weeklyBars", [])),
                "minuteBars": (yahoo_minute(sym)
                               or old_d.get("minuteBars")),
                "news": yahoo_news(code, name) or old_d.get("news", []),
            }
            apply_official_quote(_out, by_code.get(code), date)
        except Exception as e:
            print(f"detail {code} failed:", e, file=sys.stderr)
            if old_d:
                _out = old_d
        time.sleep(0.02)
        return code, _out
    from concurrent.futures import ThreadPoolExecutor as _TPE
    with _TPE(max_workers=10) as _ex:
        for _code, _d in _ex.map(_detail, sorted(codes.items())):
            if _d:
                details[_code] = _d
    # Retry missing ranking details once, sequentially: parallel Yahoo
    # failures can trip the per-host circuit breaker and silently drop
    # stocks that are actually fetchable (2026-12-30 AI榜 6檔缺明細).
    missing = [c for c in codes if c not in details]
    if missing:
        print(f"details missing {len(missing)}: {missing}; retrying",
              file=sys.stderr)
        with _HOST_LOCK:
            _HOST_FAILS.pop("query1.finance.yahoo.com", None)
        for _code in missing:
            _c, _d = _detail((_code, codes[_code]))
            if _d:
                details[_code] = _d
        still = [c for c in codes if c not in details]
        if still:
            print(f"details still missing {len(still)}: {still}",
                  file=sys.stderr)
    if details:
        data["details"] = details

    if details:
        try:
            enrich_cost_lines(details, old.get("details", {}))
        except Exception as e:
            print("cost lines failed:", e, file=sys.stderr)
        try:
            enrich_events(details, old.get("details", {}))
        except Exception as e:
            print("events failed:", e, file=sys.stderr)
        try:
            enrich_chips(details, old.get("details", {}))
        except Exception as e:
            print("chips failed:", e, file=sys.stderr)
    if rows:
        try:
            build_search(rows, date)
        except Exception as e:
            print("search build failed:", e, file=sys.stderr)
    try:
        build_nsf(details)
    except Exception as e:
        print("nsf build failed:", e, file=sys.stderr)
    try:
        refresh_gooaye()
    except Exception as e:
        print("gooaye refresh failed:", e, file=sys.stderr)

    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote", DATA_PATH,
          "sections:", {k: v.get("date") for k, v in data["sections"].items()},
          "watchlist:", len(data["watchlist"]),
          "details:", len(data["details"]))


if __name__ == "__main__":
    main()
