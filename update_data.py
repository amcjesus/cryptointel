#!/usr/bin/env python3
"""Gera data/macro.json, data/cot.json e data/etf.json no servidor do GitHub (sem CORS).

Variáveis de ambiente:
  FRED_API_KEY        (necessária para o macro)
  CRYPTOETF_API_KEY   (recomendada para ETFs; chave gratuita em cryptoetf.today)
  SOSOVALUE_API_KEY   (opcional; segundo recurso para ETFs, só total diário)

Cada dataset é independente: se um falhar, os outros são atualizados e o ficheiro
anterior do que falhou mantém-se. O código de saída é 1 se algum falhar.
"""
import html.parser, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def http(url, headers=None, data=None, timeout=30, retries=3):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403, 404):
                break  # não vale a pena repetir
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{url.split('?')[0]}: {last}")


# ------------------------------------------------------------------ MACRO (FRED)
SERIES = ["WALCL", "WRESBAL", "WTREGEN", "DTWEXBGS", "RRPONTSYD", "DFEDTARL", "DFEDTARU"]
KEEP = 600


def fetch_fred_series(series_id, key):
    q = urllib.parse.urlencode({"series_id": series_id, "api_key": key, "file_type": "json",
                                "sort_order": "asc", "limit": 100000})
    payload = json.loads(http("https://api.stlouisfed.org/fred/series/observations?" + q))
    if "error_message" in payload:
        raise RuntimeError(payload["error_message"])
    rows = []
    for o in payload.get("observations", []):
        try:
            rows.append({"date": o["date"][:10], "value": float(o["value"])})  # "." = em falta
        except (TypeError, ValueError):
            continue
    if not rows:
        raise RuntimeError("sem observações válidas")
    return rows[-KEEP:]


def build_macro():
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        raise RuntimeError("FRED_API_KEY não definida")
    series, failed = {}, []
    for sid in SERIES:
        try:
            series[sid] = fetch_fred_series(sid, key)
        except Exception as e:  # noqa: BLE001
            failed.append(f"{sid}: {e}")
    if failed:
        raise RuntimeError(" | ".join(failed))
    return {"generated_at": now_iso(), "series": series}


# ------------------------------------------------------------------ CoT (CFTC)
CFTC_TEXT_URL = "https://www.cftc.gov/dea/futures/deacmesf.htm"
CFTC_API_URL = ("https://publicreporting.cftc.gov/resource/6dca-aqww.json?"
                "cftc_contract_market_code=133741&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=1")


def check_cot(n):
    # as posições long (não comerciais + spreads + comerciais + não reportáveis) têm de somar o open interest
    long_sum = n["nonCommLong"] + n["spread"] + n["commercialLong"] + n["nonReportLong"]
    short_sum = n["nonCommShort"] + n["spread"] + n["commercialShort"] + n["nonReportShort"]
    if long_sum != n["oi"] or short_sum != n["oi"]:
        raise RuntimeError(f"posições não somam o OI (long {long_sum}, short {short_sum}, OI {n['oi']})")
    return n


def parse_cftc_text(text):
    i = text.find("Code-133741")
    if i < 0:
        raise RuntimeError("bloco BITCOIN (Code-133741) não encontrado")
    j = text.find("Code-", i + 10)
    blk = text[i:j if j > 0 else len(text)]
    d = re.search(r"AS OF (\d{2})/(\d{2})/(\d{2})", blk)
    oi = re.search(r"OPEN INTEREST:\s+([\d,]+)", blk)
    c = re.search(r"COMMITMENTS\s*\n\s*([^\n]+)", blk)
    if not (d and oi and c):
        raise RuntimeError("formato do relatório CFTC inesperado")
    vals = [int(t.replace(",", "")) for t in c.group(1).split()]
    if len(vals) != 9:
        raise RuntimeError(f"esperava 9 colunas, recebi {len(vals)}")
    mm, dd, yy = d.groups()
    keys = ["nonCommLong", "nonCommShort", "spread", "commercialLong", "commercialShort",
            "_totalLong", "_totalShort", "nonReportLong", "nonReportShort"]
    n = {k: v for k, v in zip(keys, vals) if not k.startswith("_")}
    n.update({"date": f"20{yy}-{mm}-{dd}", "oi": int(oi.group(1).replace(",", ""))})
    return check_cot(n)


def parse_cftc_api(rows):
    if not rows:
        raise RuntimeError("API CFTC sem linhas")
    r = rows[0]
    g = lambda *ks: next(int(float(r[k])) for k in ks if r.get(k) not in (None, ""))  # noqa: E731
    n = {"date": str(r["report_date_as_yyyy_mm_dd"])[:10], "oi": g("open_interest_all"),
         "nonCommLong": g("noncomm_positions_long_all"), "nonCommShort": g("noncomm_positions_short_all"),
         "spread": g("noncomm_postions_spread_all", "noncomm_positions_spread_all"),
         "commercialLong": g("comm_positions_long_all"), "commercialShort": g("comm_positions_short_all"),
         "nonReportLong": g("nonrept_positions_long_all"), "nonReportShort": g("nonrept_positions_short_all")}
    return check_cot(n)


def build_cot():
    errors = []
    for name, fn in (("relatório oficial CFTC", lambda: parse_cftc_text(http(CFTC_TEXT_URL))),
                     ("API Socrata CFTC", lambda: parse_cftc_api(json.loads(http(CFTC_API_URL))))):
        try:
            n = fn()
            return {"generated_at": now_iso(), "source": name, **n}
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
    raise RuntimeError(" | ".join(errors))


# ------------------------------------------------------------------ ETFs
FARSIDE_URL = "https://farside.co.uk/btc/"
SOSO_URLS = ["https://openapi.sosovalue.com/openapi/v2/etf/historicalInflowChart",
             "https://api.sosovalue.xyz/openapi/v2/etf/historicalInflowChart"]
ETF_TOTAL_LABEL = "Total US Spot BTC ETFs"


class _Tables(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._row, self._cell, self._in_cell = [], None, [], False

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr" and self.tables:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._in_cell, self._cell = True, []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._in_cell:
            self._row.append(" ".join("".join(self._cell).split()))
            self._in_cell = False
        elif tag == "tr" and self._row is not None and self.tables:
            if self._row:
                self.tables[-1].append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._in_cell:
            self._cell.append(data)


def _num(txt):
    t = (txt or "").strip().replace(",", "").replace("$", "")
    if t in ("", "-", "–", "—", "n/a", "N/A"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    try:
        v = float(t.strip("()"))
    except ValueError:
        return None
    return -v if neg else v


def parse_farside(page):
    p = _Tables()
    p.feed(page)
    for rows in p.tables:
        head = next((r for r in rows if "IBIT" in r and any(c.lower() == "total" for c in r)), None)
        if not head:
            continue
        funds = [(i, c) for i, c in enumerate(head) if c and c.lower() not in ("date", "total")]
        ti = next(i for i, c in enumerate(head) if c.lower() == "total")
        out = []
        for r in rows:
            if not r or not re.fullmatch(r"\d{1,2} [A-Za-z]{3} \d{4}", r[0].strip()) or len(r) <= ti:
                continue
            total = _num(r[ti])
            per = {name: _num(r[i]) for i, name in funds if i < len(r)}
            if total is None:
                continue
            d = datetime.strptime(r[0].strip(), "%d %b %Y").date().isoformat()
            out.append((d, total, per))
        if out:
            return sorted(out)
    raise RuntimeError("tabela de fluxos não encontrada na página (bloqueio ou layout novo)")


def etf_from_farside(page):
    rows = parse_farside(page)
    good = []
    for d, total, per in rows:
        if abs(sum(v for v in per.values() if v is not None) - total) <= 1.5:
            good.append((d, total, per))
    if not good or good[-1][0] != rows[-1][0]:
        raise RuntimeError("último dia da Farside não passa a verificação (soma dos fundos ≠ total)")
    d, total, per = good[-1]
    ordered = sorted(((k, v) for k, v in per.items() if v is not None), key=lambda kv: -abs(kv[1]))
    return {"source": "Farside Investors", "unit": "USD millions", "date": d, "total": total,
            "hist": [{"date": x[0], "value": x[1]} for x in good[-30:]],
            "rows": [[ETF_TOTAL_LABEL, total]] + [[k, v] for k, v in ordered]}


def etf_from_soso(key):
    errors = []
    for url in SOSO_URLS:
        try:
            body = json.dumps({"type": "us-btc-spot"}).encode()
            x = json.loads(http(url, headers={"x-soso-api-key": key, "Content-Type": "application/json"}, data=body))
            if x.get("code") not in (0, "0"):
                raise RuntimeError(str(x.get("msg") or "resposta com erro"))
            lst = x["data"]["list"]
            pts = sorted(({"date": str(o["date"])[:10], "value": round(float(o["totalNetInflow"]) / 1e6, 2)}
                          for o in lst if o.get("totalNetInflow") is not None), key=lambda q: q["date"])
            if not pts:
                raise RuntimeError("lista vazia")
            last = pts[-1]
            return {"source": "SoSoValue (apenas total diário)", "unit": "USD millions", "date": last["date"],
                    "total": last["value"], "hist": pts[-30:], "rows": [[ETF_TOTAL_LABEL, last["value"]]]}
        except Exception as e:  # noqa: BLE001
            errors.append(str(e))
    raise RuntimeError(" / ".join(errors))


CRYPTOETF_BASES = ["https://api.cryptoetf.today/api/v1", "https://api.cryptoetf.today/v1"]


def etf_from_cryptoetf(key):
    """API CryptoETF (chave gratuita; autenticação Bearer). Valores em milhões de USD."""
    errors = []
    hdr = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    for base in CRYPTOETF_BASES:
        try:
            x = json.loads(http(base + "/flows/btc", headers=hdr))
            days = x.get("days") if isinstance(x, dict) else None
            if not days:
                raise RuntimeError("resposta sem 'days'")
            pts = []
            for d in days:
                date = str(d["date"])[:10]
                if datetime.strptime(date, "%Y-%m-%d").weekday() >= 5:
                    continue  # sem sessões ao fim de semana
                pts.append({"date": date, "value": round(float(d["netFlowUsdM"]), 2)})
            pts.sort(key=lambda q: q["date"])
            if not pts:
                raise RuntimeError("sem sessões válidas")
            last = pts[-1]
            age = (datetime.now(timezone.utc).date() - datetime.strptime(last["date"], "%Y-%m-%d").date()).days
            if age > 14:
                raise RuntimeError(f"último dia com {age} dias")
            rows, detail = [[ETF_TOTAL_LABEL, last["value"]]], "apenas total diário"
            try:  # detalhe por fundo (se o plano gratuito o permitir)
                f = json.loads(http(base + "/flows/btc/funds", headers=hdr))
                day = next(q for q in f["days"] if str(q["date"])[:10] == last["date"])
                funds = [(str(q["ticker"]), float(q["netFlowUsdM"])) for q in day["funds"]]
                if funds and abs(sum(v for _, v in funds) - last["value"]) <= 1.5:
                    rows += [[k, v] for k, v in sorted(funds, key=lambda kv: -abs(kv[1]))]
                    detail = "por fundo"
            except Exception:  # noqa: BLE001
                pass
            return {"source": f"CryptoETF API ({detail})", "unit": "USD millions", "date": last["date"],
                    "total": last["value"], "hist": pts[-30:], "rows": rows}
        except Exception as e:  # noqa: BLE001
            errors.append(f"{base.split('.today')[1]}: {e}")
    raise RuntimeError(" / ".join(errors))


def page_hint(page):
    m = re.search(r"<title[^>]*>(.*?)</title>", page or "", re.I | re.S)
    title = " ".join(m.group(1).split())[:60] if m else "sem título"
    return f"página de {len(page or '')} bytes, título '{title}'"


def build_etf():
    errors = []
    ckey = os.environ.get("CRYPTOETF_API_KEY", "").strip()
    if ckey:
        try:
            return {"generated_at": now_iso(), **etf_from_cryptoetf(ckey)}
        except Exception as e:  # noqa: BLE001
            errors.append(f"CryptoETF: {e}")
    else:
        errors.append("CryptoETF: sem CRYPTOETF_API_KEY")
    page = None
    try:
        page = http(FARSIDE_URL, headers={"Accept": "text/html,application/xhtml+xml"})
        d = etf_from_farside(page)
        return {"generated_at": now_iso(), **d}
    except Exception as e:  # noqa: BLE001
        errors.append(f"Farside: {e}" + (f" ({page_hint(page)})" if page else ""))
    key = os.environ.get("SOSOVALUE_API_KEY", "").strip()
    if key:
        try:
            return {"generated_at": now_iso(), **etf_from_soso(key)}
        except Exception as e:  # noqa: BLE001
            errors.append(f"SoSoValue: {e}")
    else:
        errors.append("SoSoValue: sem SOSOVALUE_API_KEY")
    raise RuntimeError(" | ".join(errors))


# ------------------------------------------------------------------ CALENDÁRIO (FRED)
# Para cada indicador: chave (= id da série FRED), nome, categoria, impacto, hora ET, regra do período de referência,
# formato e transformação. As datas de divulgação (futuras incluídas) vêm do calendário de releases do FRED
# e os valores "atual" e "anterior" das próprias séries, assim que o FRED as publica.
MESES = ["jan.", "fev.", "mar.", "abr.", "mai.", "jun.", "jul.", "ago.", "set.", "out.", "nov.", "dez."]
CAL_INDICATORS = [
    # key, nome ({p} = período), categoria, impacto, hora ET, regra, formato, transformação
    ("CPIAUCSL", "CPI ({p}) — variação mensal", "Inflação", 3, "08:30", "prev_month", "pctm", "pct"),
    ("CPILFESL", "CPI núcleo ({p}) — variação mensal", "Inflação", 3, "08:30", "prev_month", "pctm", "pct"),
    ("PAYEMS", "Criação de emprego não agrícola ({p})", "Emprego", 3, "08:30", "prev_month", "diffk", "diff"),
    ("UNRATE", "Taxa de desemprego ({p})", "Emprego", 3, "08:30", "prev_month", "pctlvl", "lvl"),
    ("PPIFIS", "PPI ({p}) — variação mensal", "Inflação", 3, "08:30", "prev_month", "pctm", "pct"),
    ("PPIFES", "PPI núcleo ({p}) — variação mensal", "Inflação", 3, "08:30", "prev_month", "pctm", "pct"),
    ("RSAFS", "Vendas a retalho ({p}) — variação mensal", "Consumo", 3, "08:30", "prev_month", "pctm", "pct"),
    ("INDPRO", "Produção industrial ({p}) — variação mensal", "Atividade", 2, "09:15", "prev_month", "pctm", "pct"),
    ("IPMAN", "Produção da indústria transformadora ({p}) — mensal", "Atividade", 1, "09:15", "prev_month", "pctm", "pct"),
    ("TCU", "Utilização da capacidade instalada ({p})", "Atividade", 1, "09:15", "prev_month", "pctlvl", "lvl"),
    ("ICSA", "Pedidos iniciais de subsídio de desemprego", "Emprego", 2, "08:30", "week5", "k", "lvl"),
    ("CCSA", "Pedidos continuados de subsídio de desemprego", "Emprego", 1, "08:30", "week12", "M2", "lvl"),
    ("HOUST", "Construção iniciada ({p})", "Habitação", 2, "08:30", "prev_month", "M3", "lvl"),
    ("PERMIT", "Licenças de construção ({p})", "Habitação", 1, "08:30", "prev_month", "M3", "lvl"),
    ("GACDISA066MSFRBNY", "Índice Empire State ({p})", "Atividade", 2, "08:30", "same_month", "lvl1", "lvl"),
    ("GACDFSA066MSFRBPHI", "Índice Philly Fed ({p})", "Atividade", 2, "08:30", "same_month", "lvl1", "lvl"),
    ("UMCSENT", "Sentimento do consumidor Michigan ({p})", "Consumo", 2, "10:00", "same_month", "lvl1", "lvl"),
    ("DGORDER", "Encomendas de bens duráveis ({p})", "Atividade", 2, "08:30", "prev_month", "pctm", "pct"),
    ("HSN1F", "Vendas de casas novas ({p})", "Habitação", 2, "10:00", "prev_month", "kthou", "lvl"),
    ("PCEPI", "Índice PCE ({p}) — variação mensal", "Inflação", 3, "08:30", "prev_month", "pctm", "pct"),
    ("PCEPILFE", "PCE núcleo ({p}) — variação mensal", "Inflação", 3, "08:30", "prev_month", "pctm", "pct"),
    ("A191RL1Q225SBEA", "PIB do {p} (variação anualizada)", "Crescimento", 3, "08:30", "gdp", "pctlvl", "lvl"),
]
CAL_BACK_DAYS, CAL_FWD_DAYS = 12, 70


def _pt(x, nd):
    return f"{x:.{nd}f}".replace(".", ",")


def fmt_value(x, fmt):
    if x is None:
        return None
    if fmt == "pctm":
        r = round(x, 1)
        return "0,0%" if r == 0 else ("+" if r > 0 else "") + _pt(r, 1) + "%"
    if fmt == "pctlvl":
        return _pt(x, 1) + "%"
    if fmt == "lvl1":
        return _pt(x, 1)
    if fmt == "k":
        return f"{x / 1000:.0f} mil"
    if fmt == "M2":
        return _pt(x / 1e6, 2) + " M"
    if fmt == "M3":
        return _pt(x / 1000, 3) + " M"
    if fmt == "kthou":
        return f"{x:.0f} mil"
    if fmt == "diffk":
        return ("+" if x > 0 else "") + f"{x:.0f} mil"
    return _pt(x, 2)


def _transform(vals, i, tr):
    """valor da observação i (ordenadas) segundo a transformação; None se não for possível."""
    if i < 0 or i >= len(vals):
        return None
    if tr == "lvl":
        return vals[i]
    if i == 0:
        return None
    if tr == "pct":
        return (vals[i] / vals[i - 1] - 1) * 100 if vals[i - 1] else None
    if tr == "diff":
        return vals[i] - vals[i - 1]
    return None


def calendar_ref(rule, d):
    """data da observação a que a divulgação de `d` se refere, e rótulo do período."""
    if rule == "prev_month":
        y, m = (d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12)
        return datetime(y, m, 1).date(), MESES[m - 1]
    if rule == "same_month":
        label = MESES[d.month - 1]
        return datetime(d.year, d.month, 1).date(), label
    if rule == "week5":
        return d - timedelta(days=5), ""
    if rule == "week12":
        return d - timedelta(days=12), ""
    if rule == "gdp":
        q = (d.month - 1) // 3
        qn, ref = (4, datetime(d.year - 1, 10, 1).date()) if q == 0 else (q, datetime(d.year, (q - 1) * 3 + 1, 1).date())
        vint = ["estimativa adiantada", "2.ª estimativa", "3.ª estimativa"][(d.month - 1) % 3]
        return ref, f"{qn}.º trimestre — {vint}"
    raise ValueError(rule)


def fred_json(path, key, **params):
    q = urllib.parse.urlencode({**params, "api_key": key, "file_type": "json"})
    payload = json.loads(http(f"https://api.stlouisfed.org/fred/{path}?{q}"))
    if isinstance(payload, dict) and "error_message" in payload:
        raise RuntimeError(payload["error_message"])
    return payload


# ------------------------------------------------------------------ PREVISÕES E EVENTOS (Forex Factory)
# Feed semanal público: título, moeda, data (com hora de Nova Iorque), impacto, previsão e anterior (sem valor atual).
# Limite de pedidos por IP: 429 com Retry-After. Por isso lê-se no máximo de 3 em 3 horas e guarda-se a última leitura.
FF_URLS = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json", "https://nfs.faireconomy.media/ff_calendar_nextweek.json"]
FF_UA = "cryptointel-dashboard/1.0 (uso pessoal; GitHub Actions)"
FF_REFRESH_HOURS = 3
FF_MAP = [(re.compile(p, re.I), k) for p, k in [
    (r"^Core CPI m/m", "CPILFESL"), (r"^CPI m/m", "CPIAUCSL"), (r"^Core PPI m/m", "PPIFES"), (r"^PPI m/m", "PPIFIS"),
    (r"^Retail Sales m/m", "RSAFS"), (r"^Core PCE Price Index m/m", "PCEPILFE"), (r"^PCE Price Index m/m", "PCEPI"),
    (r"GDP q/q", "A191RL1Q225SBEA"), (r"^Unemployment Claims", "ICSA"), (r"^Durable Goods Orders m/m", "DGORDER"),
    (r"^New Home Sales", "HSN1F"), (r"^Housing Starts", "HOUST"), (r"^Building Permits", "PERMIT"),
    (r"^Non-Farm Employment Change", "PAYEMS"), (r"^Unemployment Rate", "UNRATE"), (r"^Industrial Production m/m", "INDPRO"),
    (r"^Capacity Utilization Rate", "TCU"), (r"^Empire State Manufacturing", "GACDISA066MSFRBNY"),
    (r"^Philly Fed Manufacturing", "GACDFSA066MSFRBPHI"), (r"UoM Consumer Sentiment", "UMCSENT"),
    (r"^CB Consumer Confidence", "CONFBOARD"), (r"^Richmond Manufacturing", "RICHMOND"), (r"^Pending Home Sales", "PENDHOME"),
    (r"NAHB Housing Market", "NAHB"), (r"^Flash Manufacturing PMI", "PMI_MFG"), (r"^Flash Services PMI", "PMI_SVC"),
    (r"^Business Inventories", "BUSINV"), (r"^Philly Fed Services", "PHILLYSVC"),
]]
FF_PT = {
    "Unemployment Claims": "Pedidos iniciais de subsídio de desemprego", "Crude Oil Inventories": "Inventários de petróleo bruto (EIA)",
    "Natural Gas Storage": "Inventários de gás natural (EIA)", "Core Durable Goods Orders m/m": "Bens duráveis sem transportes — mensal",
    "Personal Income m/m": "Rendimento pessoal — mensal", "Personal Spending m/m": "Despesas pessoais — mensal",
    "Goods Trade Balance": "Balança comercial de bens", "Prelim Wholesale Inventories m/m": "Existências grossistas (prelim.) — mensal",
    "Revised UoM Consumer Sentiment": "Sentimento do consumidor Michigan — final", "Prelim UoM Consumer Sentiment": "Sentimento do consumidor Michigan — preliminar",
    "CB Consumer Confidence": "Confiança do consumidor Conference Board", "Richmond Manufacturing Index": "Índice Richmond Fed (indústria)",
    "Pending Home Sales m/m": "Vendas de casas pendentes — mensal", "Flash Manufacturing PMI": "PMI da indústria S&P Global (flash)",
    "Flash Services PMI": "PMI de serviços S&P Global (flash)", "ISM Manufacturing PMI": "PMI da indústria ISM", "ISM Services PMI": "PMI de serviços ISM",
    "JOLTS Job Openings": "Ofertas de emprego JOLTS", "ADP Non-Farm Employment Change": "Emprego privado ADP",
    "Average Hourly Earnings m/m": "Salário médio por hora — mensal", "FOMC Meeting Minutes": "Atas da reunião do FOMC",
    "Federal Funds Rate": "Decisão de taxas da Fed", "FOMC Statement": "Comunicado do FOMC", "FOMC Press Conference": "Conferência de imprensa do FOMC",
    "Core Retail Sales m/m": "Vendas a retalho núcleo — mensal", "Retail Sales m/m": "Vendas a retalho — mensal",
    "Core PCE Price Index m/m": "PCE núcleo — mensal", "PCE Price Index m/m": "Índice PCE — mensal", "Final GDP q/q": "PIB — 3.ª estimativa (anualizado)",
    "Prelim GDP q/q": "PIB — 2.ª estimativa (anualizado)", "Advance GDP q/q": "PIB — estimativa adiantada (anualizado)",
    "Philly Fed Services Index": "Philly Fed — serviços", "NAHB Housing Market Index": "Índice NAHB do mercado imobiliário",
    "Business Inventories m/m": "Existências das empresas — mensal", "Revised UoM Inflation Expectations": "Expectativas de inflação Michigan (revistas)",
}
FF_CAT = [("Inflação", r"cpi|ppi|pce|inflation|price index"), ("Emprego", r"employment|unemployment|jobless|claims|payroll|jolts|earnings"),
          ("Bancos centrais", r"fomc|fed |federal funds|speaks|powell|minutes"), ("Habitação", r"housing|home|building permits|nahb"),
          ("Energia", r"crude|oil|gas storage|natural gas"), ("Consumo", r"retail|consumer|sentiment|spending|income"),
          ("Atividade", r"gdp|pmi|ism|production|manufacturing|durable|inventories|trade|empire|philly|richmond|capacity")]


def ff_fmt(v):
    """'218K' -> '218 mil', '0.3%' -> '0,3%', '1.31M' -> '1,31 M'; texto desconhecido fica igual."""
    if v is None:
        return None
    t = str(v).strip()
    if not t:
        return None
    m = re.fullmatch(r"([<>~]?-?\d+(?:\.\d+)?)([KMBT]?)(%?)", t)
    if not m:
        return t
    n = m.group(1).replace(".", ",")
    return n + {"K": " mil", "M": " M", "B": " B", "T": " T"}.get(m.group(2), "") + m.group(3)


def ff_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": FF_UA, "Accept": "application/json"})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                try:
                    wait = int(e.headers.get("Retry-After", "0") or 0)
                except ValueError:
                    wait = 0
                if 0 < wait <= 45:  # respeita o Retry-After se for curto
                    time.sleep(wait + 1)
                    continue
            raise RuntimeError(f"HTTP {e.code}")
        except json.JSONDecodeError:
            raise RuntimeError("resposta não é JSON")


def ff_parse(items):
    out = []
    for e in items:
        if not isinstance(e, dict) or e.get("country") != "USD":
            continue
        imp = {"High": 3, "Medium": 2, "Low": 1}.get(e.get("impact"))
        if imp is None or not e.get("title"):
            continue  # feriados e afins
        try:
            dt = datetime.fromisoformat(str(e["date"]))
        except (KeyError, ValueError):
            continue
        t = dt.strftime("%H:%M")
        key = next((k for rx, k in FF_MAP if rx.search(e["title"])), None)
        out.append({"d": dt.date().isoformat(), "t": None if t == "00:00" else t, "title": e["title"], "key": key, "imp": imp,
                    "forecast": ff_fmt(e.get("forecast")), "previous": ff_fmt(e.get("previous")), "actual": ff_fmt(e.get("actual"))})
    return out


def _read_prev(name):
    try:
        with open(os.path.join(DATA, name + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def load_ff(today):
    prev = _read_prev("calendar")
    prev_ff, ff_at = prev.get("ff") or [], prev.get("ff_at")
    try:
        fresh = ff_at and prev_ff and (datetime.now(timezone.utc) - datetime.fromisoformat(ff_at)) < timedelta(hours=FF_REFRESH_HOURS)
    except ValueError:
        fresh = False
    if fresh:
        return prev_ff, ff_at, None
    try:
        items = ff_get(FF_URLS[0])
        try:
            items = items + ff_get(FF_URLS[1])  # a semana seguinte pode ainda não existir
        except Exception:  # noqa: BLE001
            pass
        ff = [e for e in ff_parse(items) if today - timedelta(days=3) <= datetime.strptime(e["d"], "%Y-%m-%d").date() <= today + timedelta(days=16)]
        if not ff:
            raise RuntimeError("feed sem eventos dos EUA")
        return ff, now_iso(), None
    except Exception as e:  # noqa: BLE001
        return prev_ff, ff_at, f"Forex Factory: {e}" + (" (previsões da última leitura)" if prev_ff else " (sem previsões)")


def ff_title_pt(title):
    if title in FF_PT:
        return FF_PT[title]
    m = re.match(r"(.+?) Speaks$", title)
    return f"Discurso: {m.group(1)}" if m else title


def ff_cat(title):
    low = title.lower()
    return next((c for c, rx in FF_CAT if re.search(rx, low)), "")


def merge_ff(events, ff, fmt_by_key):
    used = set()
    for ev in events:
        ev["src"] = "fred"
        m = next((f for f in ff if f["d"] == ev["d"] and f["key"] == ev["key"] and id(f) not in used), None)
        ev["forecast"] = None
        if m:
            used.add(id(m))
            fc = m["forecast"]
            if fc and fmt_by_key.get(ev["key"]) == "pctm" and re.match(r"^\d", fc):
                fc = "+" + fc
            ev["forecast"] = fc
            if ev["previous"] is None and m["previous"]:
                ev["previous"] = m["previous"]
    for f in ff:
        if id(f) in used:
            continue
        events.append({"d": f["d"], "t": f["t"], "key": f["key"], "name": ff_title_pt(f["title"]), "cat": ff_cat(f["title"]),
                       "imp": f["imp"], "actual": f["actual"], "previous": f["previous"], "forecast": f["forecast"], "ref": None, "src": "ff"})
    return events


def build_calendar(today=None):
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        raise RuntimeError("FRED_API_KEY não definida")
    today = today or datetime.now(timezone.utc).date()
    lo, hi = today - timedelta(days=CAL_BACK_DAYS), today + timedelta(days=CAL_FWD_DAYS)
    events, failed = [], []
    for ikey, name, cat, imp, t, rule, fmt, tr in CAL_INDICATORS:
        try:
            obs = fetch_fred_series(ikey, key)
            dates = [o["date"] for o in obs]
            vals = [o["value"] for o in obs]
            rel = fred_json("series/release", key, series_id=ikey)["releases"][0]["id"]
            rd = fred_json("release/dates", key, release_id=rel, realtime_start=(today - timedelta(days=CAL_BACK_DAYS + 3)).isoformat(),
                           include_release_dates_with_no_data="true", sort_order="asc", limit=1000)["release_dates"]
            all_dates = sorted({r["date"] for r in rd})
            for r in rd:
                d = datetime.strptime(r["date"], "%Y-%m-%d").date()
                if not (lo <= d <= hi):
                    continue
                ref, label = calendar_ref(rule, d)
                suffix = ""
                if ikey == "UMCSENT":  # duas divulgações por mês: a primeira é preliminar, a segunda final
                    same = [x for x in all_dates if x[:7] == r["date"][:7]]
                    if len(same) >= 2:
                        suffix = " — preliminar" if r["date"] == same[0] else " — final"
                ev_name = name.replace("{p}", label) + suffix
                ri = dates.index(ref.isoformat()) if ref.isoformat() in dates else -1
                if ri >= 0 and d <= today:
                    actual, prev = _transform(vals, ri, tr), _transform(vals, ri - 1, tr)
                else:  # ainda sem valor: "anterior" = última observação conhecida
                    actual, prev = None, _transform(vals, len(vals) - 1, tr)
                events.append({"d": d.isoformat(), "t": t, "key": ikey, "name": ev_name, "cat": cat, "imp": imp,
                               "actual": fmt_value(actual, fmt), "previous": fmt_value(prev, fmt), "ref": ref.isoformat()})
        except Exception as e:  # noqa: BLE001
            failed.append(f"{ikey}: {str(e)[:80]}")
    if len(failed) > len(CAL_INDICATORS) * 0.7 or not events:
        raise RuntimeError("calendário: demasiadas falhas — " + " | ".join(failed[:6]))
    ff, ff_at, ff_warn = load_ff(today)
    if ff_warn:
        failed.append(ff_warn)
    events = merge_ff(events, ff, {i[0]: i[6] for i in CAL_INDICATORS})
    events.sort(key=lambda e: (e["d"], e["t"] or "00:00", e["name"]))
    doc = {"generated_at": now_iso(), "source": "FRED (valores e datas) + Forex Factory (previsões e eventos)", "ff_at": ff_at, "ff": ff, "events": events}
    if failed:
        doc["failed"] = failed
    return doc


# ------------------------------------------------------------------ main
DATASETS = {"macro": build_macro, "cot": build_cot, "etf": build_etf, "calendar": build_calendar}


def _strip(o):
    """remove carimbos de tempo para comparar o conteúdo real"""
    if isinstance(o, dict):
        return {k: _strip(v) for k, v in o.items() if k not in ("generated_at", "at")}
    if isinstance(o, list):
        return [_strip(x) for x in o]
    return o


def write_json(name, doc):
    os.makedirs(DATA, exist_ok=True)
    path = os.path.join(DATA, name + ".json")
    try:  # sem alterações reais: não reescreve (evita um commit por execução)
        with open(path, encoding="utf-8") as f:
            if _strip(json.load(f)) == _strip(doc):
                return False
    except (OSError, ValueError):
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))
    os.replace(tmp, path)
    return True


def main():
    status, failed = {}, False
    for name, fn in DATASETS.items():
        try:
            doc = fn()
            write_json(name, doc)
            status[name] = {"ok": True, "at": now_iso()}
            if doc.get("date"):
                status[name]["date"] = doc["date"]
            if doc.get("failed"):
                status[name]["warn"] = "; ".join(doc["failed"])[:400]
            print("OK  ", name, status[name].get("date", ""))
        except Exception as e:  # noqa: BLE001
            failed = True
            status[name] = {"ok": False, "at": now_iso(), "error": str(e)[:500]}
            print("FAIL", name, "->", e, file=sys.stderr)
    write_json("status", {"generated_at": now_iso(), "datasets": status})
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
