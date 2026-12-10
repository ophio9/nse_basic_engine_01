"""NSE Research Platform backend (FastAPI + SQLite). Run: uvicorn app:app --reload
Swap sqlite3 for PostgreSQL by changing db() and the SCHEMA types; SQL is otherwise portable."""
import csv, io, math, os, re, sqlite3, datetime as dt
from collections import defaultdict
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

DB_PATH = os.getenv("NSE_DB", "nse.db")
MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
WHT = 0.15  # Kenya resident dividend withholding tax; edit if rules change
UNIVERSE = [("SCOM","Safaricom","Telecommunications & Technology"),("EQTY","Equity Group","Banking"),("KCB","KCB Group","Banking"),("COOP","Co-operative Bank","Banking"),("NCBA","NCBA Group","Banking"),("ABSA","Absa Bank Kenya","Banking"),("SCBK","Standard Chartered Kenya","Banking"),("DTK","Diamond Trust Bank","Banking"),("IMH","I&M Group","Banking"),("SBIC","Stanbic Holdings","Banking"),("EABL","East African Breweries","Manufacturing & Allied"),("BAT","BAT Kenya","Manufacturing & Allied"),("KEGN","KenGen","Energy & Petroleum"),("KPLC","Kenya Power","Energy & Petroleum"),("TOTL","TotalEnergies Marketing Kenya","Energy & Petroleum"),("BAMB","Bamburi Cement","Construction & Allied"),("KNRE","Kenya Re","Insurance"),("JUB","Jubilee Holdings","Insurance"),("CIC","CIC Insurance","Insurance"),("KQ","Kenya Airways","Commercial & Services"),("NMG","Nation Media Group","Commercial & Services"),("SASN","Sasini","Agricultural"),("KUKZ","Kakuzi","Agricultural"),("ICDC","Centum Investment","Investment"),("GLD","ABSA NewGold ETF","ETF")]
SECTORS = sorted({u[2] for u in UNIVERSE})
BANKFIN = {"Banking", "Insurance"}
INFO = lambda t: next((u for u in UNIVERSE if u[0] == t), (t, t, ""))
FIN = ["year","revenue","gross_profit","operating_profit","net_income","total_assets","total_equity","total_debt","cash","ebitda","interest_expense","op_cash_flow","capex","current_assets","current_liabilities","shares_m"]
KINDS = {"prices": ("price_daily", ["date","close","volume","vwap","source"]),
         "divs": ("dividend", ["ex_date","amount","type","book_closure","source"]),
         "acts": ("corp_action", ["date","type","ratio","source"]),
         "fin": ("financial", FIN + ["source"]),
         "news": ("announcement", ["date","title","url","text","source"])}
TEXT = {"date","ex_date","type","book_closure","title","url","text","source"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS company(ticker TEXT PRIMARY KEY,name TEXT,sector TEXT);
CREATE TABLE IF NOT EXISTS price_daily(ticker TEXT,date TEXT,close REAL,volume REAL,vwap REAL,source TEXT,PRIMARY KEY(ticker,date));
CREATE TABLE IF NOT EXISTS corp_action(ticker TEXT,date TEXT,type TEXT,ratio REAL,source TEXT,PRIMARY KEY(ticker,date,type));
CREATE TABLE IF NOT EXISTS dividend(ticker TEXT,ex_date TEXT,amount REAL,type TEXT,book_closure TEXT,source TEXT,PRIMARY KEY(ticker,ex_date,type));
CREATE TABLE IF NOT EXISTS financial(ticker TEXT,year INT,revenue REAL,gross_profit REAL,operating_profit REAL,net_income REAL,total_assets REAL,total_equity REAL,total_debt REAL,cash REAL,ebitda REAL,interest_expense REAL,op_cash_flow REAL,capex REAL,current_assets REAL,current_liabilities REAL,shares_m REAL,source TEXT,PRIMARY KEY(ticker,year));
CREATE TABLE IF NOT EXISTS announcement(ticker TEXT,date TEXT,title TEXT,url TEXT,text TEXT,source TEXT);
"""
def db():
    c = sqlite3.connect(DB_PATH); c.row_factory = sqlite3.Row; c.executescript(SCHEMA); return c

def num(v):
    try: return float(v)
    except (TypeError, ValueError): return None

def import_rows(kind, t, text, replace=True):
    table, cols = KINDS[kind]
    rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(io.StringIO(text))]
    with db() as c:
        c.execute("INSERT OR IGNORE INTO company VALUES(?,?,?)", (t, INFO(t)[1], INFO(t)[2]))
        if replace: c.execute(f"DELETE FROM {table} WHERE ticker=?", (t,))
        for r in rows:
            vals = [(r.get(k) or None) if k in TEXT else num(r.get(k)) for k in cols]
            c.execute(f"INSERT OR REPLACE INTO {table}(ticker,{','.join(cols)}) VALUES({','.join('?' * (len(cols) + 1))})", (t, *vals))
    return len(rows)

def load(t):
    with db() as c:
        q = lambda s: [dict(r) for r in c.execute(s, (t,))]
        return dict(prices=q("SELECT * FROM price_daily WHERE ticker=? ORDER BY date"), divs=q("SELECT * FROM dividend WHERE ticker=? ORDER BY ex_date"),
                    acts=q("SELECT * FROM corp_action WHERE ticker=? ORDER BY date"), fin=q("SELECT * FROM financial WHERE ticker=? ORDER BY year"),
                    news=q("SELECT * FROM announcement WHERE ticker=? ORDER BY date DESC LIMIT 5"))

# ---------- corporate-action adjustment: ratio = new shares per old share ----------
def fac(d, acts):
    f = 1.0
    for a in acts:
        if a["date"] > d: f *= a["ratio"] or 1
    return f
def adj_prices(D): return [(p["date"], p["close"] / fac(p["date"], D["acts"]), p["volume"] or 0) for p in D["prices"] if p["close"] and p["close"] > 0]
def dps_by_year(D):
    o = defaultdict(float)
    for x in D["divs"]:
        if x["amount"]: o[x["ex_date"][:4]] += x["amount"] / fac(x["ex_date"], D["acts"])
    return dict(sorted(o.items()))
def dv(a, b): return None if a is None or b in (None, 0) else a / b

def liquidity(t):
    p = load(t)["prices"][-250:]
    if not p: return dict(flags=["No price data loaded"], zero_vol_share=None)
    z = sum(1 for x in p if not x["volume"]) / len(p); age = (dt.date.today() - dt.date.fromisoformat(p[-1]["date"])).days; fl = []
    if z > .3: fl.append(f"Thin trading: {z:.0%} of last {len(p)} sessions had zero volume")
    if age > 14: fl.append(f"Stale price: last quote {age} days old")
    return dict(flags=fl, zero_vol_share=z)

def metrics(t, tax=0.30):
    D = load(t); sector = INFO(t)[2]; bank = sector in BANKFIN; P = adj_prices(D); px = P[-1][1] if P else None
    out = dict(ticker=t, sector=sector, price=px, bank=bank, fy=None, rows=[])
    if not D["fin"]: return out
    f = D["fin"][-1]; out["fy"] = int(f["year"]); sh = f["shares_m"]; eps = dv(f["net_income"], sh); bv = dv(f["total_equity"], sh)
    dps = dps_by_year(D).get(str(out["fy"])); mc = px * sh if px and sh else None; debt, cash = f["total_debt"] or 0, f["cash"] or 0
    ev = mc + debt - cash if mc is not None else None
    fcf = f["op_cash_flow"] - (f["capex"] or 0) if f["op_cash_flow"] is not None else None
    ic = (f["total_equity"] or 0) + debt - cash; op = f["operating_profit"]
    R = out["rows"]; add = lambda n, v, u, fx: R.append(dict(name=n, value=v, unit=u, formula=fx))
    add("ROE", dv(f["net_income"], f["total_equity"]), "pct", "Net income / year-end equity")
    add("ROA", dv(f["net_income"], f["total_assets"]), "pct", "Net income / total assets")
    if not bank: add("ROIC", dv(op * (1 - tax) if op is not None else None, ic), "pct", f"Operating profit x (1-{tax:.0%} tax) / (equity+debt-cash)")
    add("Gross margin", dv(f["gross_profit"], f["revenue"]), "pct", "Gross profit / revenue")
    add("Operating margin", dv(op, f["revenue"]), "pct", "Operating profit / revenue")
    add("Net margin", dv(f["net_income"], f["revenue"]), "pct", "Net income / revenue")
    add("EPS (KES)", eps, "n", "Net income / shares (m)"); add("BVPS (KES)", bv, "n", "Equity / shares (m)")
    add("P/E", dv(px, eps) if eps and eps > 0 else None, "x", "Latest price / EPS"); add("P/B", dv(px, bv) if bv and bv > 0 else None, "x", "Latest price / BVPS")
    add("Earnings yield", dv(eps, px), "pct", "EPS / price")
    gy = dv(dps, px); add("Dividend yield", gy, "pct", f"FY adj. DPS {dps} / price"); add("Net dividend yield (after WHT)", gy * (1 - WHT) if gy is not None else None, "pct", f"Gross yield x (1-{WHT:.0%} withholding tax)")
    add("Payout ratio", dv(dps, eps) if eps and eps > 0 else None, "pct", "DPS / EPS")
    if bank: add("Debt-to-equity", "n/a (bank/insurer)", "s", "Use CBK/IRA capital ratios instead")
    else:
        add("EV/EBITDA", dv(ev, f["ebitda"]) if f["ebitda"] and f["ebitda"] > 0 else None, "x", "(Mkt cap + debt - cash) / EBITDA")
        add("Debt-to-equity", dv(debt, f["total_equity"]), "x", "Total debt / equity"); add("Interest coverage", dv(op, f["interest_expense"]), "x", "Operating profit / interest expense")
        add("Current ratio", dv(f["current_assets"], f["current_liabilities"]), "x", "Current assets / current liabilities")
        add("Free cash flow (KES m)", fcf, "n0", "Operating cash flow - capex"); add("Cash conversion", dv(f["op_cash_flow"], f["net_income"]) if (f["net_income"] or 0) > 0 else None, "x", "Operating cash flow / net income")
    out.update(eps=eps, bv=bv, fcf=fcf, shares=sh, ni=f["net_income"], g={r["name"]: r["value"] for r in R}); return out

def fmtv(r):
    v, u = r["value"], r["unit"]
    if v is None: return "n/a"
    return v if u == "s" else f"{v*100:.1f}%" if u == "pct" else f"{v:.2f}x" if u == "x" else f"{v:,.0f}" if u == "n0" else f"{v:,.2f}"

def screen(cr=None, sector=None):
    c = dict(max_pe=15, max_pb=1.5, min_roe=12, min_yield=4, min_div_years=3, need_fcf=True); c.update(cr or {}); res = []
    with db() as k: tickers = [r[0] for r in k.execute("SELECT DISTINCT ticker FROM financial")]
    for t in tickers:
        if sector and INFO(t)[2] != sector: continue
        m = metrics(t); g = m.get("g")
        if not g: continue
        yrs = sum(1 for v in dps_by_year(load(t)).values() if v > 0)
        ck = [g.get("P/E") is not None and g["P/E"] <= c["max_pe"], g.get("P/B") is not None and g["P/B"] <= c["max_pb"], g.get("ROE") is not None and g["ROE"] * 100 >= c["min_roe"],
              g.get("Dividend yield") is not None and g["Dividend yield"] * 100 >= c["min_yield"], yrs >= c["min_div_years"], (not c["need_fcf"]) or m["bank"] or (m["fcf"] or 0) > 0]
        res.append(dict(ticker=t, sector=m["sector"], fy=m["fy"], pe=g.get("P/E"), pb=g.get("P/B"), roe=g.get("ROE"), div_yield=g.get("Dividend yield"), div_years=yrs, met=sum(ck), of=6, passes=all(ck)))
    return sorted(res, key=lambda r: -r["met"])

def valuation(t, p):
    m = metrics(t)
    if not m["fy"]: raise HTTPException(404, "No financials loaded")
    if p.get("rf") is None: raise HTTPException(422, "Provide rf (risk-free %, e.g. current Kenya 10-yr bond yield). No default is assumed.")
    r = p["rf"] + p.get("beta", 1) * p.get("erp", 6); g, tg, pe = p.get("growth", 8), p.get("terminal", 5), p.get("target_pe", 10)
    base = m["ni"] if m["bank"] else (m["fcf"] if m["fcf"] is not None else m["ni"]); dcf = None
    if m["shares"] and base and base > 0 and r > tg:
        c = base; pv = 0
        for y in range(1, 6): c *= 1 + g / 100; pv += c / (1 + r / 100) ** y
        dcf = (pv + c * (1 + tg / 100) / ((r - tg) / 100) / (1 + r / 100) ** 5) / m["shares"]
    gr = math.sqrt(22.5 * m["eps"] * m["bv"]) if m["eps"] and m["bv"] and m["eps"] > 0 and m["bv"] > 0 else None
    mult = pe * m["eps"] if m["eps"] and m["eps"] > 0 else None; px = m["price"]
    up = lambda v: (v / px - 1) if v and px else None
    return dict(ticker=t, price=px, discount_rate_pct=r, base_cash_flow_kes_m=base, graham=dict(value=gr, upside=up(gr), formula="sqrt(22.5*EPS*BVPS)"),
                dcf=dict(value=dcf, upside=up(dcf), formula="5y growth then Gordon terminal value", inputs=dict(growth=g, terminal=tg, discount=r)), multiple=dict(value=mult, upside=up(mult), formula="target P/E x EPS"), label="ESTIMATE - illustrative, not advice")

# ---------- AI research pipeline (grounded RAG over the loaded database) ----------
SYSTEM = """You are an equity research assistant for the Nairobi Securities Exchange (NSE, Kenya). Currency is KES; financials are KES millions.
Use ONLY the DATA block for numbers, dates and filings. Never invent prices, dividends or financials; if something is not in DATA, say 'not in loaded data'.
Prefix every statement with one tag: [FACT] (reported/loaded data), [CALCULATED] (derived from DATA, show the formula), [ESTIMATE] (model output with stated assumptions) or [COMMENTARY] (general analysis; general knowledge allowed only here and marked unverified).
Cite the basis in parentheses: financial year, ex-dividend date, announcement date or source. Flag thin liquidity and bank/insurer comparability issues.
Do not give personalised financial advice. End with one line: 'Research information only, not financial advice.'"""

def context(tickers):
    L = []
    for t in tickers:
        D = load(t); m = metrics(t); i = INFO(t); P = adj_prices(D)
        L.append(f"== {t} | {i[1]} | {i[2]} | prices KES, financials KES m ==")
        if P:
            yrs = max((dt.date.fromisoformat(P[-1][0]) - dt.date.fromisoformat(P[0][0])).days / 365.25, 0.01)
            L.append(f"[price, source: loaded NSE closes] split/bonus-adjusted close {P[0][0]}={P[0][1]:.2f}; {P[-1][0]}={P[-1][1]:.2f}; CAGR {((P[-1][1] / P[0][1]) ** (1 / yrs) - 1):.1%}; {len(P)} sessions")
        else: L.append("[price] not in loaded data")
        dy = dps_by_year(D); L.append("[dividends, adj DPS KES by ex-date year] " + (", ".join(f"{k}:{v:.2f}" for k, v in dy.items()) or "not in loaded data"))
        for f in D["fin"]: L.append(f"[financials FY{int(f['year'])}] " + ", ".join(f"{k}={f[k]}" for k in FIN[1:] if f[k] is not None))
        if m["rows"]: L.append(f"[calculated FY{m['fy']} at price {m['price']}] " + "; ".join(f"{r['name']}={fmtv(r)} ({r['formula']})" for r in m["rows"]))
        L.append("[liquidity] " + ("; ".join(liquidity(t)["flags"]) or "no flags"))
        for n in D["news"]: L.append(f"[announcement {n['date']}] {n['title']} {n['url'] or ''} :: {(n['text'] or '')[:600]}")
    return "\n".join(L)

def detect(q, extra):
    s = list(extra or [])
    for tk, name, _ in UNIVERSE:
        if tk not in s and (re.search(rf"\b{re.escape(tk)}\b", q) or name.lower() in q.lower()): s.append(tk)
    return s[:6]

def research(q, tickers=None):
    ts = detect(q, tickers); ctx = context(ts)
    if re.search(r"screen|undervalu|cheap|high roe|best", q, re.I):
        sec = next((s for s in SECTORS if s.lower().split(" &")[0] in q.lower()), None)
        ctx += "\n== SCREEN (default criteria, loaded data only) ==\n" + "\n".join(f"{r['ticker']} FY{r['fy']} P/E={r['pe']} P/B={r['pb']} ROE={r['roe']} yield={r['div_yield']} div_years={r['div_years']} met={r['met']}/6" for r in screen(None, sec)[:10])
    if not os.getenv("ANTHROPIC_API_KEY"):
        return dict(mode="offline", tickers=ts, answer="[OFFLINE MODE: set ANTHROPIC_API_KEY for LLM synthesis. Grounded data packet below.]\n\n" + ctx)
    import anthropic
    r = anthropic.Anthropic().messages.create(model=MODEL, max_tokens=1800, system=SYSTEM, messages=[{"role": "user", "content": f"DATA:\n{ctx}\n\nQUESTION: {q}"}])
    return dict(mode="llm", tickers=ts, answer="".join(b.text for b in r.content if b.type == "text"))

# ---------- charts & report export ----------
def _plt():
    import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt; return plt
def fig_bytes(fig, fmt="png", dpi=200):
    b = io.BytesIO(); fig.savefig(b, format=fmt, dpi=dpi, bbox_inches="tight"); _plt().close(fig); return b.getvalue()
def price_chart(t, fmt="png", dpi=200):
    D = load(t); P = adj_prices(D)
    if not P: raise HTTPException(404, "No price data loaded")
    plt = _plt(); x = [dt.date.fromisoformat(a) for a, _, _ in P]; c = [b for _, b, _ in P]; vol = [e for _, _, e in P]
    fig, (a, b) = plt.subplots(2, 1, figsize=(10, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    a.plot(x, c, lw=1.2, label="Close (split/bonus-adjusted, KES)")
    if len(c) >= 50: a.plot(x[49:], [sum(c[i - 49:i + 1]) / 50 for i in range(49, len(c))], lw=1, label="SMA 50")
    for d in D["divs"]:
        i = next((k for k, p in enumerate(P) if p[0] >= d["ex_date"]), None)
        if i is not None: a.plot(x[i], c[i], "^", color="orange", ms=5)
    a.set_title(f"{t} - adjusted close (triangles = ex-dividend)"); a.legend(); b.bar(x, vol, width=1.0, color="grey"); b.set_ylabel("Volume")
    return fig_bytes(fig, fmt, dpi)
def div_chart(t, fmt="png", dpi=200):
    dy = dps_by_year(load(t))
    if not dy: raise HTTPException(404, "No dividend data loaded")
    plt = _plt(); fig, a = plt.subplots(figsize=(10, 4)); a.bar(list(dy), list(dy.values()), color="#0f6b4f"); a.set_title(f"{t} - dividend per share by ex-date year (adj., KES)")
    return fig_bytes(fig, fmt, dpi)

def report_model(t, ai=False, tax=0.30):
    D = load(t); m = metrics(t, tax); P = adj_prices(D); dy = dps_by_year(D); facts = []
    if P: facts.append(f"Adjusted price {P[0][0]}: KES {P[0][1]:.2f}; {P[-1][0]}: KES {P[-1][1]:.2f} (loaded NSE closes).")
    if dy: facts.append(f"Dividends in {len(dy)} years ({min(dy)}-{max(dy)}); latest-year adjusted DPS KES {list(dy.values())[-1]:.2f}.")
    if D["fin"]: a, b = D["fin"][0], D["fin"][-1]; facts.append(f"Revenue KES m {a['revenue']} (FY{int(a['year'])}) to {b['revenue']} (FY{int(b['year'])}); net income {a['net_income']} to {b['net_income']}.")
    com = research(f"Write concise tear-sheet commentary on growth drivers, dividend consistency and key risks for {t}.", [t])["answer"] if ai else "Not generated. Request with ?ai=true (needs ANTHROPIC_API_KEY)."
    return dict(title=f"{INFO(t)[1]} ({t}) - Tear sheet", sub=f"{INFO(t)[2]} | NSE Kenya | KES | generated {dt.date.today()}", facts=facts or ["No data loaded."], m=m, flags=liquidity(t)["flags"], commentary=com)

def charts_for(t):
    out = []
    for fn in (price_chart, div_chart):
        try: out.append(fn(t, "png", 150))
        except HTTPException: pass
    return out

def build_docx(t, ai, tax):
    from docx import Document; from docx.shared import Inches
    R = report_model(t, ai, tax); d = Document(); d.add_heading(R["title"], 0); d.add_paragraph(R["sub"])
    d.add_heading("1. Historical facts", 1); [d.add_paragraph(f, style="List Bullet") for f in R["facts"]]
    d.add_heading(f"2. Calculated metrics (FY{R['m']['fy']})", 1); tb = d.add_table(rows=1, cols=3); tb.style = "Light Grid Accent 1"
    for i, h in enumerate(("Metric", "Value", "Formula")): tb.rows[0].cells[i].text = h
    for r in R["m"]["rows"]:
        c = tb.add_row().cells; c[0].text, c[1].text, c[2].text = r["name"], str(fmtv(r)), r["formula"]
    d.add_heading("3. Charts", 1); [d.add_picture(io.BytesIO(p), width=Inches(6)) for p in charts_for(t)]
    d.add_heading("4. Data-quality flags", 1); d.add_paragraph("; ".join(R["flags"]) or "None raised.")
    d.add_heading("5. Commentary", 1); [d.add_paragraph(x) for x in R["commentary"].split("\n") if x.strip()]
    d.add_paragraph("Research information only, not personalised financial advice."); b = io.BytesIO(); d.save(b); return b.getvalue()

def build_pdf(t, ai, tax):
    from reportlab.lib.pagesizes import A4; from reportlab.lib.styles import getSampleStyleSheet; from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from xml.sax.saxutils import escape as esc
    R = report_model(t, ai, tax); s = getSampleStyleSheet(); b = io.BytesIO(); S = [Paragraph(esc(R["title"]), s["Title"]), Paragraph(esc(R["sub"]), s["Normal"]), Paragraph("1. Historical facts", s["Heading2"])]
    S += [Paragraph("- " + esc(f), s["Normal"]) for f in R["facts"]] + [Paragraph(f"2. Calculated metrics (FY{R['m']['fy']})", s["Heading2"])]
    tbl = Table([["Metric", "Value", "Formula"]] + [[r["name"], str(fmtv(r)), Paragraph(esc(r["formula"]), s["BodyText"])] for r in R["m"]["rows"]], colWidths=[130, 80, 260])
    tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), .3, "grey"), ("BACKGROUND", (0, 0), (-1, 0), "#e6efe9"), ("FONTSIZE", (0, 0), (-1, -1), 8)])); S.append(tbl); S.append(Paragraph("3. Charts", s["Heading2"]))
    S += [Image(io.BytesIO(p), width=470, height=282) for p in charts_for(t)]
    S += [Paragraph("4. Data-quality flags", s["Heading2"]), Paragraph(esc("; ".join(R["flags"]) or "None raised."), s["Normal"]), Paragraph("5. Commentary", s["Heading2"])]
    S += [Paragraph(esc(x), s["Normal"]) for x in R["commentary"].split("\n") if x.strip()] + [Spacer(1, 8), Paragraph("Research information only, not personalised financial advice.", s["Italic"])]
    SimpleDocTemplate(b, pagesize=A4).build(S); return b.getvalue()

def build_xlsx(t, tax):
    from openpyxl import Workbook
    D = load(t); m = metrics(t, tax); wb = Workbook(); ws = wb.active; ws.title = "Ratios"; ws.append(["Metric", "Value", "Formula", f"FY{m['fy']}"])
    for r in m["rows"]: ws.append([r["name"], r["value"], r["formula"]])
    for name, rows, cols in (("Prices", D["prices"], ["date", "close", "volume", "vwap"]), ("Dividends", D["divs"], ["ex_date", "amount", "type", "book_closure"]), ("Actions", D["acts"], ["date", "type", "ratio"]), ("Financials", D["fin"], FIN)):
        w = wb.create_sheet(name); w.append(cols); [w.append([r.get(c) for c in cols]) for r in rows]
    b = io.BytesIO(); wb.save(b); return b.getvalue()

def build_csv(t, tax):
    m = metrics(t, tax); b = io.StringIO(); w = csv.writer(b); w.writerow(["ticker", "fy", "metric", "value", "formula"])
    for r in m["rows"]: w.writerow([t, m["fy"], r["name"], r["value"], r["formula"]])
    return b.getvalue().encode()

# ---------- API ----------
app = FastAPI(title="NSE Research Platform")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.get("/api/tickers")
def tickers(): return [dict(ticker=a, name=b, sector=c) for a, b, c in UNIVERSE]
@app.post("/api/import/{kind}/{ticker}")
async def imp(kind: str, ticker: str, request: Request, replace: bool = True):
    if kind not in KINDS: raise HTTPException(400, f"kind must be one of {list(KINDS)}")
    return dict(imported=import_rows(kind, ticker.upper(), (await request.body()).decode("utf-8-sig"), replace))
@app.get("/api/all")
def all_data():
    with db() as c: ts = [r[0] for r in c.execute("SELECT ticker FROM company")]
    return {t: {k: load(t)[k] for k in ("prices", "divs", "acts", "fin")} for t in ts}
@app.get("/api/ratios/{t}")
def ratios(t: str, tax: float = 0.30): m = metrics(t.upper(), tax); m.pop("g", None); return m
@app.post("/api/screen")
async def scr(body: dict = None): body = body or {}; return screen(body.get("criteria"), body.get("sector"))
@app.post("/api/valuation/{t}")
async def val(t: str, body: dict): return valuation(t.upper(), body)
@app.post("/api/research")
async def rs(body: dict): return research(body["question"], [x.upper() for x in body.get("tickers", [])])
@app.get("/api/liquidity/{t}")
def liq(t: str): return liquidity(t.upper())
@app.get("/api/chart/{name}")
def chart(name: str, kind: str = "price"):
    t, fmt = name.rsplit(".", 1)
    if fmt not in ("png", "svg"): raise HTTPException(400, "png or svg")
    data = (div_chart if kind == "dividend" else price_chart)(t.upper(), fmt, 300)
    return Response(data, media_type="image/png" if fmt == "png" else "image/svg+xml")
@app.get("/api/report/{name}")
def report(name: str, ai: bool = False, tax: float = 0.30):
    t, fmt = name.rsplit(".", 1); t = t.upper()
    types = dict(docx="application/vnd.openxmlformats-officedocument.wordprocessingml.document", pdf="application/pdf", xlsx="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", csv="text/csv")
    if fmt not in types: raise HTTPException(400, f"format must be one of {list(types)}")
    data = {"docx": lambda: build_docx(t, ai, tax), "pdf": lambda: build_pdf(t, ai, tax), "xlsx": lambda: build_xlsx(t, tax), "csv": lambda: build_csv(t, tax)}[fmt]()
    return Response(data, media_type=types[fmt], headers={"Content-Disposition": f'attachment; filename="{t}_report.{fmt}"'})
app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static"), html=True), name="ui")
