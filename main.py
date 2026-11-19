"""
Whoop Trader - Fases 1 e 2
- Manhã: puxa sono/recovery da Whoop e manda o veredito no Telegram.
- 14h (dias úteis): pergunta o resultado do trade e salva a resposta.
Tudo é salvo em data/log.csv (uma linha por dia).

Uso:
  python main.py auth <CODIGO>   -> primeira autorização da Whoop
  python main.py run             -> execução normal (agendada)
"""

import base64
import csv
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from cryptography.fernet import Fernet, InvalidToken

# ============================ CONFIGURAÇÃO ============================
TZ = ZoneInfo("America/Los_Angeles")

GREEN_MIN = 67          # recovery >= 67  -> verde
RED_MAX = 33            # recovery <= 33  -> vermelho (entre os dois -> amarelo)
LOW_SLEEP_HOURS = 6.0   # abaixo disso, manda um aviso extra

MORNING_START = (5, 30)  # começa a checar a Whoop às 5h30
RECHECK_HOUR = 11        # confere de novo às 11h (caso você edite o sono no app)
ASK_HOUR = 14           # hora da pergunta do resultado (dias úteis)
NUDGE_HOUR = 17         # lembrete se ainda não respondeu
TRADING_WEEKDAYS = {0, 1, 2, 3, 4}  # seg a sex

REDIRECT_URI = os.environ.get("WHOOP_REDIRECT_URI", "http://localhost:8080/callback")
# =====================================================================

WHOOP_TOKEN_URL = "https://api.prod.whoop.com/oauth/oauth2/token"
WHOOP_API = "https://api.prod.whoop.com/developer/v2"
TG_API = "https://api.telegram.org/bot{token}/{method}"

STATE_FILE = "state.enc"
LOG_FILE = os.path.join("data", "log.csv")
LOG_FIELDS = [
    "data", "sono_horas", "sono_performance", "sono_eficiencia",
    "recovery", "hrv_ms", "fc_repouso", "strain_ontem", "veredito",
    "operou", "resultado",
]

DIAS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]


# ------------------------------ estado ------------------------------
def _fernet():
    key = os.environ.get("STATE_KEY", "")
    if not key:
        sys.exit("Falta o segredo STATE_KEY no GitHub.")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "rb") as f:
            return json.loads(_fernet().decrypt(f.read()))
    except InvalidToken:
        sys.exit("Não consegui abrir o state.enc: o STATE_KEY mudou?")


def save_state(state):
    with open(STATE_FILE, "wb") as f:
        f.write(_fernet().encrypt(json.dumps(state).encode()))


# ------------------------------ planilha ------------------------------
def read_log():
    if not os.path.exists(LOG_FILE):
        return []
    with open(LOG_FILE, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def upsert_log(day, **fields):
    rows = read_log()
    key = day.isoformat()
    row = next((r for r in rows if r["data"] == key), None)
    if row is None:
        row = {k: "" for k in LOG_FIELDS}
        row["data"] = key
        rows.append(row)
    for k, v in fields.items():
        row[k] = "" if v is None else str(v)
    rows.sort(key=lambda r: r["data"])
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        w.writeheader()
        w.writerows(rows)


# ------------------------------ telegram ------------------------------
def tg(method, **params):
    token = os.environ["TELEGRAM_TOKEN"].strip()
    r = requests.post(TG_API.format(token=token, method=method), json=params, timeout=30)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method} falhou: {data.get('description')}")
    return data["result"]


def send_csv(state):
    """Manda o log.csv: como texto (fácil de copiar) e como arquivo."""
    if not os.path.exists(LOG_FILE):
        send(state, "Ainda não tem nada salvo.")
        return
    with open(LOG_FILE, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8")
    if len(text) <= 3900:  # limite de uma mensagem do Telegram
        tg("sendMessage", chat_id=state["chat_id"], text=text)
    token = os.environ["TELEGRAM_TOKEN"].strip()
    r = requests.post(TG_API.format(token=token, method="sendDocument"),
                      data={"chat_id": state["chat_id"],
                            "caption": "📎 Histórico completo. Copie o texto (ou use o arquivo) e cole no Ronin Journal → Revisão → Importar CSV."},
                      files={"document": ("log.csv", raw, "text/csv")}, timeout=30)
    if not r.json().get("ok"):
        raise RuntimeError(f"Telegram sendDocument falhou: {r.text[:200]}")


def send(state, text):
    if not state.get("chat_id"):
        print("Sem chat_id ainda. Manda um 'oi' pro bot.")
        return
    tg("sendMessage", chat_id=state["chat_id"], text=text)


HELP = (
    "Comandos:\n"
    "• Resultado do dia: +350, -200 ou 0\n"
    "• Não operou: nao operei\n"
    "• Dia específico: 14/11 +300\n"
    "• /status: últimos 5 dias\n"
    "• /csv: histórico completo pra colar no painel"
)

NO_TRADE_WORDS = {"nao operei", "não operei", "nao", "não", "off", "nada", "folga"}


def parse_amount(text):
    """'+350', '-200', '-$200', '$1.200', '350,50' -> float. None se não for número."""
    t = text.strip().replace(" ", "").replace("$", "").replace("US", "").replace("R", "")
    if not re.fullmatch(r"[+-]?\d[\d.,]*", t):
        return None
    sign = -1 if t.startswith("-") else 1
    t = t.lstrip("+-")
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", t):     # 1.200 / 1,200 = mil e duzentos
        t = re.sub(r"[.,]", "", t)
    else:
        t = t.replace(",", ".")
    try:
        return sign * float(t)
    except ValueError:
        return None


def parse_reply(text, today):
    """Retorna (dia ou None, 'pnl'|'off'|None, valor)."""
    text = text.strip().lower()
    day = None
    m = re.match(r"^(\d{1,2})/(\d{1,2})\s+(.+)$", text)
    if m:
        d, mo, text = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        try:
            day = date(today.year, mo, d)
            if day > today:
                day = date(today.year - 1, mo, d)
        except ValueError:
            return None, None, None
    if text in NO_TRADE_WORDS:
        return day, "off", None
    amount = parse_amount(text)
    if amount is not None:
        return day, "pnl", amount
    return day, None, None


def fmt_money(v):
    s = f"{abs(v):,.2f}".rstrip("0").rstrip(".")
    return ("+" if v >= 0 else "-") + "$" + s


def status_text():
    rows = read_log()[-5:]
    if not rows:
        return "Ainda não tem nada salvo."
    lines = ["Últimos dias:"]
    for r in rows:
        d = date.fromisoformat(r["data"])
        rec = f"{r['recovery']}%" if r["recovery"] else "?"
        res = r["resultado"] or ("não operou" if r["operou"] == "não" else "sem resposta")
        if r["resultado"]:
            res = fmt_money(float(r["resultado"]))
        lines.append(f"{d:%d/%m} {DIAS[d.weekday()]}: recovery {rec} · {res}")
    return "\n".join(lines)


def process_updates(state, today):
    updates = tg("getUpdates", offset=state.get("tg_offset", 0), timeout=0)
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        chat = msg.get("chat") or {}
        text = msg.get("text")
        if not text or chat.get("type") != "private":
            continue
        if not state.get("chat_id"):
            state["chat_id"] = chat["id"]
            print("chat_id registrado.")
            continue  # a primeira mensagem (o "oi") só serve pra identificar você
        if chat["id"] != state["chat_id"]:
            continue  # ignora qualquer outra pessoa

        if text.startswith("/status"):
            send(state, status_text())
            continue
        if text.startswith("/csv"):
            send_csv(state)
            continue
        if text.startswith("/"):
            send(state, HELP)
            continue

        day, kind, value = parse_reply(text, today)
        if kind is None:
            send(state, "Não entendi 🤔\n\n" + HELP)
            continue
        if day is None:
            # sem data: vale pra pergunta pendente; se não tiver, vale pra hoje
            day = date.fromisoformat(state["pending_date"]) if state.get("pending_date") else today

        if kind == "off":
            upsert_log(day, operou="não", resultado="")
            reply = f"✅ Anotado: não operou em {day:%d/%m}."
        else:
            upsert_log(day, operou="sim", resultado=value)
            reply = f"✅ Anotado: {fmt_money(value)} em {day:%d/%m}."
        if state.get("pending_date") == day.isoformat():
            state.pop("pending_date", None)
        send(state, reply)


# ------------------------------ whoop ------------------------------
def whoop_token(state, code=None):
    cid = os.environ["WHOOP_CLIENT_ID"].strip()
    secret = os.environ["WHOOP_CLIENT_SECRET"].strip()
    data = {"client_id": cid, "client_secret": secret}
    if code:
        data.update(grant_type="authorization_code", code=code, redirect_uri=REDIRECT_URI)
    else:
        if not state.get("refresh_token"):
            raise RuntimeError("Whoop ainda não autorizada. Roda o workflow com o código.")
        data.update(grant_type="refresh_token", refresh_token=state["refresh_token"], scope="offline")
    r = requests.post(WHOOP_TOKEN_URL, data=data, timeout=30)
    if r.status_code == 401 and "invalid_client" in r.text:
        # algumas configurações exigem as credenciais no cabeçalho (Basic auth)
        body = {k: v for k, v in data.items() if k not in ("client_id", "client_secret")}
        r = requests.post(WHOOP_TOKEN_URL, data=body, auth=(cid, secret), timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Token da Whoop falhou ({r.status_code}): {r.text[:300]}")
    tok = r.json()
    if tok.get("refresh_token"):
        state["refresh_token"] = tok["refresh_token"]
        save_state(state)  # salva na hora: o refresh token antigo deixa de valer
    return tok["access_token"]


def whoop_get(access, path, **params):
    r = requests.get(f"{WHOOP_API}{path}", headers={"Authorization": f"Bearer {access}"},
                     params=params, timeout=30)
    r.raise_for_status()
    return r.json()


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def verdict(recovery):
    if recovery >= GREEN_MIN:
        return "verde", "🟢 SINAL VERDE\nPode operar normal hoje. Segue o plano, sem forçar."
    if recovery <= RED_MAX:
        return "vermelho", "🔴 SINAL VERMELHO\nHoje fica de fora. Proteger a conta também é trade."
    return "amarelo", "🟡 SINAL AMARELO\nOpera reduzido: lote menor ou só o melhor setup."


def build_morning(today, m):
    h = int(m["sleep_hours"])
    mins = round((m["sleep_hours"] - h) * 60)
    if mins == 60:
        h, mins = h + 1, 0
    lines = [
        "🌅 Bom dia, Juan!",
        "",
        f"😴 Sono: {h}h{mins:02d} (performance {m['sleep_perf']}% · eficiência {m['sleep_eff']}%)",
        f"💚 Recovery: {m['recovery']}%",
        f"❤️ HRV: {m['hrv']} ms · FC repouso: {m['rhr']} bpm",
    ]
    if m["strain"] is not None:
        lines.append(f"🔥 Strain de ontem: {m['strain']}")
    lines.append("")
    if today.weekday() in TRADING_WEEKDAYS:
        lines.append(m["verdict_text"])
    else:
        lines.append("📅 Fim de semana: só pra registro.")
    if m["sleep_hours"] < LOW_SLEEP_HOURS:
        lines.append(f"⚠️ Dormiu menos de {LOW_SLEEP_HOURS:g}h: atenção redobrada.")
    return "\n".join(lines)


def metrics_from(rec, sleep, cycles):
    ss = sleep["score"]["stage_summary"]
    asleep_ms = (ss.get("total_light_sleep_time_milli", 0)
                 + ss.get("total_slow_wave_sleep_time_milli", 0)
                 + ss.get("total_rem_sleep_time_milli", 0))
    strain = None
    ids = [c["id"] for c in cycles]
    if rec["cycle_id"] in ids:
        i = ids.index(rec["cycle_id"])
        if i + 1 < len(cycles):
            prev = cycles[i + 1]
            if prev.get("score_state") == "SCORED" and prev.get("score"):
                strain = round(prev["score"]["strain"], 1)
    rs = rec["score"]
    recovery = round(rs["recovery_score"])
    color, vtext = verdict(recovery)
    return {
        "sleep_hours": asleep_ms / 3_600_000,
        "sleep_perf": round(sleep["score"].get("sleep_performance_percentage") or 0),
        "sleep_eff": round(sleep["score"].get("sleep_efficiency_percentage") or 0),
        "recovery": recovery,
        "hrv": round(rs["hrv_rmssd_milli"]),
        "rhr": round(rs["resting_heart_rate"]),
        "strain": strain,
        "color": color,
        "verdict_text": vtext,
    }


def log_fields(m):
    return dict(sono_horas=round(m["sleep_hours"], 2), sono_performance=m["sleep_perf"],
                sono_eficiencia=m["sleep_eff"], recovery=m["recovery"], hrv_ms=m["hrv"],
                fc_repouso=m["rhr"], strain_ontem=m["strain"], veredito=m["color"])


def recheck(state, today):
    """Às 11h: busca de novo os dados de hoje. Se mudaram (ex.: você editou o sono
    no app da Whoop), reescreve a linha e avisa no Telegram o que mudou."""
    access = whoop_token(state)
    recs = [r for r in whoop_get(access, "/recovery", limit=3).get("records", [])
            if r.get("score_state") == "SCORED"]
    cycles = whoop_get(access, "/cycle", limit=4).get("records", [])
    for rec in recs:
        sleep = whoop_get(access, f"/activity/sleep/{rec['sleep_id']}")
        if sleep.get("score_state") != "SCORED" or not sleep.get("end"):
            continue
        if parse_ts(sleep["end"]).astimezone(TZ).date() != today:
            continue
        new = log_fields(metrics_from(rec, sleep, cycles))
        old = next((r for r in read_log() if r["data"] == today.isoformat()), {})
        labels = {"sono_horas": "Sono", "sono_performance": "Performance", "sono_eficiencia": "Eficiência",
                  "recovery": "Recovery", "hrv_ms": "HRV", "fc_repouso": "FC repouso",
                  "strain_ontem": "Strain de ontem", "veredito": "Sinal"}
        def show(k, v):
            if v in ("", None):
                return "—"
            if k == "sono_horas":
                h = float(v); H = int(h); M = round((h - H) * 60)
                if M == 60:
                    H, M = H + 1, 0
                return f"{H}h{M:02d}"
            return str(v)
        changes = [f"• {labels[k]}: {show(k, old.get(k))} → {show(k, v)}"
                   for k, v in new.items() if str(old.get(k, "")) != ("" if v is None else str(v))]
        if changes:
            upsert_log(today, **new)
            send(state, "🔄 Double check da Whoop: os dados de hoje mudaram:\n"
                        + "\n".join(changes))
        else:
            print("Double check: nada mudou.")
        break
    state["recheck_date"] = today.isoformat()


def morning(state, today):
    """Busca os últimos recoveries da Whoop e grava todo dia que ainda não tem dados.
    Assim, mesmo se o GitHub pular execuções, nenhum dia fica sem registro.
    O resumo no Telegram só é mandado para o dia de hoje (uma vez)."""
    access = whoop_token(state)
    recs = [r for r in whoop_get(access, "/recovery", limit=10).get("records", [])
            if r.get("score_state") == "SCORED"]
    if not recs:
        print("Nenhum recovery pontuado ainda.")
        return
    cycles = whoop_get(access, "/cycle", limit=11).get("records", [])  # mais recente primeiro
    rows = {r["data"]: r for r in read_log()}

    for rec in recs:
        sleep = whoop_get(access, f"/activity/sleep/{rec['sleep_id']}")
        if sleep.get("score_state") != "SCORED" or not sleep.get("end"):
            continue
        day = parse_ts(sleep["end"]).astimezone(TZ).date()
        if day > today:
            continue
        is_today = day == today
        if not is_today and rows.get(day.isoformat(), {}).get("recovery"):
            continue  # dia antigo já gravado
        if is_today and state.get("morning_sent_date") == today.isoformat():
            continue

        m = metrics_from(rec, sleep, cycles)
        upsert_log(day, **log_fields(m))
        if is_today:
            send(state, build_morning(today, m))
            state["last_sleep_id"] = rec["sleep_id"]
            state["morning_sent_date"] = today.isoformat()
        else:
            print(f"Dia {day} recuperado (sem mensagem).")


# ------------------------------ principal ------------------------------
def run():
    state = load_state()
    now = datetime.now(TZ)
    today = now.date()

    process_updates(state, today)
    save_state(state)

    if (MORNING_START <= (now.hour, now.minute)
            and state.get("morning_sent_date") != today.isoformat()):
        try:
            morning(state, today)
        except Exception as e:
            print(f"Erro na manhã: {e}")
            if ("Token da Whoop" in str(e) or "não autorizada" in str(e)) and state.get("auth_alert_date") != today.isoformat():
                send(state, "⚠️ A conexão com a Whoop caiu. Precisa autorizar de novo (link de autorização + workflow Autorizar Whoop).")
                state["auth_alert_date"] = today.isoformat()
        save_state(state)

    if (now.hour >= RECHECK_HOUR and state.get("morning_sent_date") == today.isoformat()
            and state.get("recheck_date") != today.isoformat()):
        try:
            recheck(state, today)
        except Exception as e:
            print(f"Erro no double check: {e}")
        save_state(state)

    if today.weekday() in TRADING_WEEKDAYS:
        answered = any(r["data"] == today.isoformat() and r["operou"] for r in read_log())
        if (now.hour >= ASK_HOUR and state.get("asked_date") != today.isoformat()
                and not answered):
            send(state, "📊 Pregão fechado! Qual foi o resultado de hoje?\n"
                        "Responde tipo +350, -200, 0 ou 'nao operei'.")
            state["asked_date"] = today.isoformat()
            state["pending_date"] = today.isoformat()
            save_state(state)
        if (now.hour >= NUDGE_HOUR and state.get("pending_date") == today.isoformat()
                and state.get("nudged_date") != today.isoformat()):
            send(state, "⏰ Ainda falta o resultado de hoje. Manda aí: +350, -200 ou 'nao operei'.")
            state["nudged_date"] = today.isoformat()
            save_state(state)


def auth(code):
    state = load_state()
    tg("deleteWebhook")  # garante que o bot antigo não tem webhook travando as mensagens
    whoop_token(state, code=code.strip())
    print("✅ Whoop autorizada.")
    process_updates(state, datetime.now(TZ).date())
    save_state(state)
    if state.get("chat_id"):
        send(state, "✅ Whoop conectada! Amanhã cedo chega seu primeiro resumo.\n\n" + HELP)
    else:
        print("⚠️ Não achei sua mensagem no Telegram. Manda um 'oi' pro bot; "
              "na próxima execução ele te reconhece.")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "auth":
        auth(sys.argv[2])
    elif len(sys.argv) >= 2 and sys.argv[1] == "run":
        run()
    else:
        sys.exit(__doc__)
