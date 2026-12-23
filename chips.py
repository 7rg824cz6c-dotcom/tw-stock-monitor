#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
籌碼面模組 — 三大法人買賣超 + 融資融券餘額

資料來源皆為證交所官方管道:
  1. openapi.twse.com.tw      政府資料開放授權條款第1版(優先)
  2. www.twse.com.tw/rwd/...  證交所網站自身的 JSON 端點(個股層級法人資料
                              僅此處提供;非爬 HTML 頁面)

資料每天收盤後才公布,所以任何法人訊號最快只能在「隔天」執行。
本模組把每天抓到的資料存進本地 SQLite,自行累積歷史,避免重複請求。
"""

import json
import os
import re
import sqlite3
import time
import urllib.request
from datetime import datetime, timedelta

import pandas as pd

import netutil as N

DB = "chips.db"
UA = {"User-Agent": "Mozilla/5.0 (compatible; personal-research-script)"}

OPENAPI_T86 = "https://openapi.twse.com.tw/v1/fund/T86"
OPENAPI_MARGIN = "https://openapi.twse.com.tw/v1/exchangeReport/MI_MARGN"
WEB_T86 = ("https://www.twse.com.tw/rwd/zh/fund/T86"
           "?date={d}&selectType=ALL&response=json")
WEB_MARGIN = ("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
              "?date={d}&selectType=ALL&response=json")


def _get(url, timeout=25):
    # 走 netutil:處理 Python 3.13+ 對證交所憑證的嚴格驗證問題
    return N.get_json(url, timeout=timeout, headers=UA)


def _keep(code):
    """要存的代號:4 碼股票(含 0050 這類 4 碼 ETF),加上 00 開頭的 5~6 碼 ETF(00878、00631L、00679B、00405A);
    權證(6 碼數字、不是 00 開頭)不存。"""
    return bool(re.fullmatch(r"\d{4}|00\d{3,4}[A-Z]?", code))


def is_etf(code):
    return str(code).startswith("00")


def _f(x):
    """把 '1,234' / '--' / '' 轉成 float。"""
    try:
        s = str(x).replace(",", "").strip()
        return float(s) if s not in ("", "-", "--", "N/A") else 0.0
    except (ValueError, AttributeError):
        return 0.0


# ============================================================
# 建立本地資料庫
# ============================================================

def init_db(path=DB):
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS inst (
        date TEXT, code TEXT,
        foreign_net REAL,   -- 外資買賣超(股)
        trust_net   REAL,   -- 投信買賣超(股)
        dealer_net  REAL,   -- 自營商買賣超(股)
        total_net   REAL,
        PRIMARY KEY (date, code));
    CREATE TABLE IF NOT EXISTS margin (
        date TEXT, code TEXT,
        margin_bal REAL,    -- 融資餘額(張)
        short_bal  REAL,    -- 融券餘額(張)
        PRIMARY KEY (date, code));
    CREATE INDEX IF NOT EXISTS ix_inst_code ON inst(code, date);
    CREATE INDEX IF NOT EXISTS ix_mgn_code  ON margin(code, date);
    """)
    con.commit()
    return con


# ============================================================
# 抓取
# ============================================================

def fetch_institutional(date=None):
    """
    三大法人買賣超(個股)。date=None 抓最新;給 'YYYYMMDD' 抓指定日。
    回傳 DataFrame[code, foreign_net, trust_net, dealer_net, total_net]
    """
    rows, src = None, ""
    if date is None:
        try:
            rows, src = _get(OPENAPI_T86), "openapi"
        except Exception:
            date = datetime.now().strftime("%Y%m%d")
    if rows is None:
        d = _get(WEB_T86.format(d=date))
        if d.get("stat") != "OK":
            return pd.DataFrame()
        fields = d.get("fields", [])
        rows = [dict(zip(fields, r)) for r in d.get("data", [])]
        src = "web"

    def pick(r, *names):
        # 先找『欄位名完全相同』再退回『包含』:T86 的『外資自營商買賣超股數』排在
        # 『自營商買賣超股數』前面、也包含這串字,只用包含式會抓到外資自營商那欄
        # (幾乎永遠是 0),導致自營商買賣超整批存成 0。
        for n in names:
            for k in r:
                if n == str(k).strip():
                    return _f(r[k])
        for n in names:
            for k in r:
                if n in str(k):
                    return _f(r[k])
        return 0.0

    recs = []
    for r in rows:
        code = str(r.get("證券代號") or r.get("Code") or "").strip()
        if not _keep(code):
            continue
        fn = pick(r, "外陸資買賣超股數(不含外資自營商)", "外資買賣超股數", "ForeignInvestors")
        tn = pick(r, "投信買賣超股數", "SecuritiesInvestmentTrust")
        dn = pick(r, "自營商買賣超股數", "Dealer")
        tot = pick(r, "三大法人買賣超股數", "TotalInstitutional")
        recs.append({"code": code, "foreign_net": fn, "trust_net": tn,
                     "dealer_net": dn, "total_net": tot or (fn + tn + dn)})
    df = pd.DataFrame(recs)
    if not df.empty:
        df.attrs["source"] = src
    return df


def fetch_margin(date=None):
    """
    融資融券餘額(個股),單位:張。

    ⚠️ 證交所這個端點的欄位名稱有重複:
       ['股票代號','股票名稱','融資買進','融資賣出','現金償還','前日餘額','今日餘額','限額',
        '融券買進','融券賣出','現券償還','前日餘額','今日餘額','限額','資券互抵','註記']
       「前日餘額」「今日餘額」「限額」各出現兩次(融資一次、融券一次)。
       用 dict(zip(fields, row)) 轉換會讓後者覆蓋前者,且欄位數從 16 縮成 13,
       位置索引也跟著錯位 —— 這會讓融資餘額變成融券餘額。
       所以這裡一律以「原始 list + 欄位位置」處理,不轉 dict。
    """
    rows = None
    if date is None:
        try:
            rows = _get(OPENAPI_MARGIN)
        except Exception:
            date = datetime.now().strftime("%Y%m%d")

    recs = []
    if rows is not None:
        # OpenAPI 回傳的是 dict 且欄位名不重複。證交所曾把欄位名從英文改成中文
        # (Code→股票代號、MarginBalance→融資今日餘額),只認英文會每天安靜地解析出 0 筆,
        # 融資資料因此停更好幾週——中英文都認;若有資料卻解析不出任何一筆,改走網頁版端點。
        for r in rows:
            code = str(r.get("Code") or r.get("股票代號") or "").strip()
            if _keep(code):
                recs.append({"code": code,
                             "margin_bal": _f(r.get("MarginBalance")
                                              or r.get("MarginPurchaseTodayBalance")
                                              or r.get("融資今日餘額")),
                             "short_bal": _f(r.get("ShortBalance")
                                             or r.get("ShortSaleTodayBalance")
                                             or r.get("融券今日餘額"))})
        if recs:
            return pd.DataFrame(recs)
        date = datetime.now().strftime("%Y%m%d")

    d = _get(WEB_MARGIN.format(d=date))
    if d.get("stat") != "OK":
        return pd.DataFrame()

    # 找出含「股票代號」的那張表(該端點會回多張表)
    blk = None
    for t in d.get("tables", []):
        f = t.get("fields", [])
        if f and any("代號" in str(x) for x in f) and len(t.get("data", [])) > 50:
            blk = t
            break
    if blk is None:
        return pd.DataFrame()

    fields = blk.get("fields", [])
    # 依「第 N 次出現」定位,避開重複名稱
    def nth_index(name, n=1):
        cnt = 0
        for i, f in enumerate(fields):
            if str(f).strip() == name:
                cnt += 1
                if cnt == n:
                    return i
        return -1

    i_code = next((i for i, f in enumerate(fields) if "代號" in str(f)), 0)
    i_mgn = nth_index("今日餘額", 1)      # 第一個 = 融資
    i_sht = nth_index("今日餘額", 2)      # 第二個 = 融券
    if i_mgn < 0:
        i_mgn, i_sht = 6, 12              # 退回已知的標準位置

    for row in blk.get("data", []):
        if not isinstance(row, (list, tuple)) or len(row) <= i_mgn:
            continue
        code = str(row[i_code]).strip()
        if not _keep(code):
            continue
        recs.append({
            "code": code,
            "margin_bal": _f(row[i_mgn]),
            "short_bal": _f(row[i_sht]) if 0 <= i_sht < len(row) else 0.0,
        })
    return pd.DataFrame(recs)


# ---------- 上櫃(櫃買中心)----------
# 櫃買中心網站的 JSON 端點可指定日期(OpenAPI 只有最新一天);休市日回傳 stat=ok 但沒有資料。
WEB_TPEX_INST = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={d}&response=json"
WEB_TPEX_MARGIN = "https://www.tpex.org.tw/www/zh-tw/margin/balance?date={d}&response=json"


def _tpex_rows(url, date):
    d = _get(url.format(d=f"{date[:4]}/{date[4:6]}/{date[6:]}"), timeout=40)
    if str(d.get("stat", "")).lower() != "ok" or str(d.get("date", "")) != date:
        return []
    tables = d.get("tables") or []
    return (tables[0].get("data") or []) if tables else []


def fetch_institutional_otc(date):
    """上櫃三大法人(股)。欄位每 3 欄一組(買進/賣出/買賣超):外資不含外資自營商、外資自營商、外資合計、
    投信、自營商自行買賣、自營商避險、自營商合計,最後是三大法人合計——
    取第 5 欄(外資不含外資自營商,跟上市 T86 同定義)、第 14 欄(投信)、第 23 欄(自營商合計)、第 24 欄(合計)。"""
    recs = []
    for r in _tpex_rows(WEB_TPEX_INST, date):
        code = str(r[0]).strip()
        if _keep(code) and len(r) >= 24:
            recs.append({"code": code, "foreign_net": _f(r[4]), "trust_net": _f(r[13]),
                         "dealer_net": _f(r[22]), "total_net": _f(r[23])})
    return pd.DataFrame(recs)


def fetch_margin_otc(date):
    """上櫃融資融券餘額(張):第 7 欄資餘額、第 15 欄券餘額。"""
    recs = []
    for r in _tpex_rows(WEB_TPEX_MARGIN, date):
        code = str(r[0]).strip()
        if _keep(code) and len(r) >= 15:
            recs.append({"code": code, "margin_bal": _f(r[6]), "short_bal": _f(r[14])})
    return pd.DataFrame(recs)


def _write(con, df, table, d):
    """把一天的資料寫進 inst / margin(同日同代號會覆蓋,重複執行不會重複寫)。"""
    if df.empty:
        return 0
    df = df.copy()
    df["date"] = d
    cols = (["date", "code", "foreign_net", "trust_net", "dealer_net", "total_net"] if table == "inst"
            else ["date", "code", "margin_bal", "short_bal"])
    df[cols].to_sql("tmp_w", con, if_exists="replace", index=False)
    con.execute(f"INSERT OR REPLACE INTO {table} SELECT * FROM tmp_w")
    con.execute("DROP TABLE tmp_w")
    return len(df)


def update_otc(con, date):
    """抓指定日的上櫃法人與融資;兩張都抓到才記進 otc_dates(之後回補會跳過)。回傳 (法人筆數, 融資筆數)。"""
    con.execute("CREATE TABLE IF NOT EXISTS otc_dates (date TEXT PRIMARY KEY, n_inst INTEGER, n_margin INTEGER)")
    n = _write(con, fetch_institutional_otc(date), "inst", date)
    nm = _write(con, fetch_margin_otc(date), "margin", date)
    if n and nm:
        con.execute("INSERT OR REPLACE INTO otc_dates VALUES (?,?,?)", (date, n, nm))
    con.commit()
    return n, nm


def backfill_otc(con, days=5, pause=2.0):
    """回補上櫃籌碼:只補資料庫裡已經有上市資料、但還沒有上櫃資料的交易日(由新到舊,最多 days 天)。"""
    con.execute("CREATE TABLE IF NOT EXISTS otc_dates (date TEXT PRIMARY KEY, n_inst INTEGER, n_margin INTEGER)")
    done = {r[0] for r in con.execute("SELECT date FROM otc_dates")}
    todo = [r[0] for r in con.execute("SELECT DISTINCT date FROM inst ORDER BY date DESC") if r[0] not in done][:days]
    for d in todo:
        try:
            n, nm = update_otc(con, d)
            print(f"  上櫃 {d}:法人 {n} / 融資 {nm} 檔")
        except Exception as e:
            print(f"  上櫃 {d} 失敗:{e}")
        time.sleep(pause)
    return len(todo)


def backfill_etf(con, days=20, recent=120, pause=3.0):
    """回補 ETF 籌碼:以前只存 4 碼代號,00878、00919 這類 5~6 碼 ETF 沒有資料。
    只補最近 recent 個交易日裡還沒有 5 碼以上代號的日子(由新到舊,一次最多 days 天),每晚補一點,不會一次打太多請求。"""
    dates = [r[0] for r in con.execute("SELECT DISTINCT date FROM inst ORDER BY date DESC LIMIT ?", (recent,))]
    have = {r[0] for r in con.execute("SELECT DISTINCT date FROM inst WHERE length(code) > 4")}
    todo = [d for d in dates if d not in have][:days]
    for d in todo:
        try:
            n, nm = update_today(con, d)
            print(f"  ETF 回補 {d}:法人 {n} / 融資 {nm} 檔")
        except Exception as e:
            print(f"  ETF 回補 {d} 失敗:{e}")
        time.sleep(pause)
    return len(todo)


def update_today(con, date=None, only=None):
    """
    抓當日籌碼並寫進資料庫(重複執行不會重複寫)。
    only="inst" 或 "margin" 可只補其中一張表。
    回傳 (法人筆數, 融資筆數)。
    """
    # 一律用『明確日期』抓:OpenAPI 回應裡沒有資料日期,當天資料還沒公布時會給前一個交易日,
    # 直接蓋上今天的日期會把前一天的籌碼標成今天。指定日期時,資料還沒公布會回傳空表、不寫入,
    # 之後的回補(backfill)會補上,不會留下標錯日期的資料。
    d = date or datetime.now().strftime("%Y%m%d")
    date = d
    n = nm = 0
    inst = fetch_institutional(date) if only != "margin" else pd.DataFrame()
    if not inst.empty:
        inst["date"] = d
        inst[["date", "code", "foreign_net", "trust_net", "dealer_net",
              "total_net"]].to_sql("tmp_i", con, if_exists="replace", index=False)
        con.execute("INSERT OR REPLACE INTO inst SELECT * FROM tmp_i")
        con.execute("DROP TABLE tmp_i")
        n += len(inst)
    mgn = fetch_margin(date) if only != "inst" else pd.DataFrame()
    if not mgn.empty:
        mgn["date"] = d
        mgn[["date", "code", "margin_bal", "short_bal"]].to_sql(
            "tmp_m", con, if_exists="replace", index=False)
        con.execute("INSERT OR REPLACE INTO margin SELECT * FROM tmp_m")
        con.execute("DROP TABLE tmp_m")
        nm = len(mgn)
    con.commit()
    if only is None and n:                  # 上市有資料(是交易日)就順便抓上櫃;上櫃失敗不影響上市
        try:
            on, onm = update_otc(con, d)
            n, nm = n + on, nm + onm
        except Exception as e:
            print(f"  上櫃籌碼 {d} 抓取失敗(之後回補):{e}")
    return n, nm


def repair_dealer(con):
    """舊版解析把自營商買賣超存成 0(抓到『外資自營商』那欄),但『三大法人合計』有包含自營商。
    用 合計 − 外資 − 投信 還原;只改『自營商為 0 但合計對不上』的列,可重複執行。回傳修正筆數。"""
    n = con.execute("UPDATE inst SET dealer_net = total_net - foreign_net - trust_net "
                    "WHERE dealer_net = 0 AND ABS(total_net - foreign_net - trust_net) > 0.5").rowcount
    con.commit()
    return n


def backfill(con, days=90, pause=3.0, start=None):
    """
    回補歷史籌碼資料。每個交易日一次請求,請保持 pause≥3 秒。
    這是給回測用的;日常監控只需要 update_today()。
    已抓過的日期會自動跳過,中斷後重跑可接續。
    T86 資料自民國101年5月2日(2012-05-02)起提供,可回補十三年以上。
    """
    # 兩張表分開檢查 —— 只看 inst 的話,法人補完後融資就永遠補不到了
    have_i = {r[0] for r in con.execute("SELECT DISTINCT date FROM inst")}
    have_m = {r[0] for r in con.execute("SELECT DISTINCT date FROM margin")}
    have = have_i & have_m
    day = datetime.now()
    stop = datetime.strptime(start, "%Y%m%d") if start else None
    if stop and stop < datetime(2012, 5, 2):
        print("注意:T86 資料自民國101年5月2日(2012-05-02)起才提供")
        stop = datetime(2012, 5, 2)
    limit = days * 2 if not stop else (datetime.now() - stop).days + 10
    done = 0
    for _ in range(limit):
        if not stop and done >= days:
            break
        if stop and day <= stop:
            break
        day -= timedelta(days=1)
        if day.weekday() >= 5:
            continue
        d = day.strftime("%Y%m%d")
        if d in have:
            done += 1
            continue
        need = "margin" if (d in have_i and d not in have_m) else None
        try:
            n, nm = update_today(con, d, only=need)
            if n or nm:
                done += 1
                parts = []
                if n:
                    parts.append(f"法人 {n}")
                if nm:
                    parts.append(f"融資 {nm}")
                print(f"  回補 {d}:{' / '.join(parts)} 檔")
        except Exception as e:
            print(f"  {d} 失敗:{e}")
        time.sleep(pause)
    ni = con.execute("SELECT COUNT(DISTINCT date) FROM inst").fetchone()[0]
    nm = con.execute("SELECT COUNT(DISTINCT date) FROM margin").fetchone()[0]
    print(f"完成:法人 {ni} 個交易日 / 融資 {nm} 個交易日")
    if nm < ni * 0.8:
        print(f"  ⚠ 融資涵蓋僅 {nm/max(ni,1)*100:.0f}%。診斷:python chips.py --check")


# ============================================================
# 特徵計算
# ============================================================

def chip_features(con, codes, lookback=20):
    """
    回傳 {code: {...籌碼特徵...}}

    foreign_net_5    外資近5日累計買賣超(張)
    foreign_streak   外資連續買超(正)/賣超(負)天數
    foreign_pct      外資5日累計買超 ÷ 5日累計成交量,需外部傳入成交量才算
    trust_net_5      投信近5日累計(張)
    trust_streak     投信連續買超天數
    margin_chg_5     融資餘額5日變化率(%)
    """
    q = "SELECT date, code, foreign_net, trust_net, dealer_net FROM inst ORDER BY date"
    inst = pd.read_sql(q, con)
    mgn = pd.read_sql("SELECT date, code, margin_bal FROM margin ORDER BY date", con)
    if inst.empty:
        return {}

    out = {}
    inst_g = {c: g for c, g in inst.groupby("code")}
    mgn_g = {c: g for c, g in mgn.groupby("code")} if not mgn.empty else {}

    for code in codes:
        g = inst_g.get(code)
        if g is None or len(g) < 3:
            continue
        g = g.tail(lookback)
        f = g["foreign_net"] / 1000.0     # 股 → 張
        t = g["trust_net"] / 1000.0

        def streak(s):
            n, sign = 0, 0
            for v in reversed(s.tolist()):
                if v > 0 and sign >= 0:
                    sign, n = 1, n + 1
                elif v < 0 and sign <= 0:
                    sign, n = -1, n + 1
                else:
                    break
            return n * sign

        rec = {
            "foreign_net_1": round(f.iloc[-1], 1),
            "foreign_net_5": round(f.tail(5).sum(), 1),
            "foreign_net_20": round(f.sum(), 1),
            "foreign_streak": streak(f),
            "trust_net_1": round(t.iloc[-1], 1),
            "trust_net_5": round(t.tail(5).sum(), 1),
            "trust_streak": streak(t),
            "days": len(g),
        }
        m = mgn_g.get(code)
        if m is not None and len(m) >= 6:
            mb = m["margin_bal"].tail(6).tolist()
            rec["margin_chg_5"] = round(
                (mb[-1] / mb[0] - 1) * 100, 1) if mb[0] else 0.0
        out[code] = rec
    return out


if __name__ == "__main__":
    import sys
    con = init_db()
    if "--backfill-otc" in sys.argv:          # --backfill-otc 250:補上櫃最近 250 個交易日
        i = sys.argv.index("--backfill-otc")
        backfill_otc(con, days=int(sys.argv[i + 1]) if len(sys.argv) > i + 1 else 60)
    elif "--backfill" in sys.argv:
        i = sys.argv.index("--backfill")
        arg = sys.argv[i + 1] if len(sys.argv) > i + 1 else "90"
        if len(arg) == 8 and arg.isdigit():      # --backfill 20240101
            print(f"回補至 {arg}(可中斷,重跑會自動接續)")
            backfill(con, start=arg)
        else:
            backfill(con, days=int(arg))
    elif "--check" in sys.argv:
        print("測試 OpenAPI 端點…")
        for nm, url in (("三大法人 T86", OPENAPI_T86), ("融資融券", OPENAPI_MARGIN)):
            try:
                d = _get(url)
                print(f"  ✓ {nm}:{len(d)} 筆")
            except Exception as e:
                print(f"  ✗ {nm}:{e} → 將自動改用證交所網站 JSON 端點")
        print("\n測試網站端點(往前找最近有資料的交易日)…")
        for nm, fn, url in (("三大法人", fetch_institutional, WEB_T86),
                            ("融資融券", fetch_margin, WEB_MARGIN)):
            got = False
            for back in range(0, 7):
                d = (datetime.now() - timedelta(days=back)).strftime("%Y%m%d")
                try:
                    df = fn(d)
                    if len(df):
                        print(f"  ✓ {nm}:{d} 共 {len(df)} 檔")
                        got = True
                        break
                except Exception:
                    continue
            if not got:
                print(f"  ✗ {nm}:近 7 天都抓不到。原始欄位如下,供比對:")
                try:
                    raw = _get(url.format(d=datetime.now().strftime("%Y%m%d")))
                    if isinstance(raw, dict):
                        print(f"      stat={raw.get('stat')}")
                        for t in raw.get("tables", [])[:3]:
                            print(f"      表『{t.get('title','')[:20]}』"
                                  f"欄位:{t.get('fields', [])[:8]}")
                        if raw.get("fields"):
                            print(f"      欄位:{raw['fields'][:8]}")
                except Exception as e:
                    print(f"      無法取得:{type(e).__name__}: {e}")

        con2 = init_db()
        ni = con2.execute("SELECT COUNT(*) FROM inst").fetchone()[0]
        nm2 = con2.execute("SELECT COUNT(*) FROM margin").fetchone()[0]
        print(f"\n本地資料庫:法人 {ni:,} 筆 / 融資 {nm2:,} 筆")
        if nm2 == 0 and ni > 0:
            print("  → 融資從未成功寫入。回補時該端點一直失敗。")
    else:
        n, nm = update_today(con)
        print(f"更新今日籌碼:法人 {n} 檔 / 融資 {nm} 檔")
