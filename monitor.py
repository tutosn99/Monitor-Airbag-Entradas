#!/usr/bin/env python3
"""Monitor de entradas.

Abre la página pública del evento en AllAccess, lee la disponibilidad del sector
buscado (por defecto "Campo") y manda UN aviso push por ntfy cuando pasa a disponible.
No compra, no inicia sesión y no avanza en el flujo de compra.

De dónde sale el dato: la página incluye un JSON ("shows") con todos los sectores y sus
tarifas, el mismo que usa la ticketera para dibujar la lista "Seleccionar sector".
Ojo: "available" a nivel sector es true aunque esté agotado; el dato real es el
"available" de cada tarifa ("rates").

Configuración por variables de entorno (las dos primeras son obligatorias):
  TICKET_URL         link de la página del evento
  NTFY_TOPIC         nombre (secreto) del canal de ntfy
  SECTOR_REGEX       sector a vigilar                 (default: \\bcampo\\b)
  SHOW_REGEX         función a vigilar, por fecha     (default: 11/12/2026)
  SECTOR_LABEL       nombre para avisos y página      (default: Campo)
  ERROR_ALERT_AFTER  fallas seguidas antes de avisar  (default: 9, unas 3 horas)
  BROWSER_CHANNEL    navegador instalado a usar       (default: el de Playwright)
  NTFY_SERVER        servidor ntfy                    (default: https://ntfy.sh)
  STATE_FILE         archivo de estado                (default: docs/status.json)

Uso:
  python monitor.py           # chequea, avisa si corresponde y guarda el estado
  python monitor.py --check   # chequea e imprime el resultado, sin avisar ni guardar
  python monitor.py --test    # manda una notificación de prueba

Código de salida: 0 en modo normal (los errores quedan en la página de estado);
con --check, 2 si no se pudo determinar la disponibilidad.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SECTOR_RE = os.getenv("SECTOR_REGEX") or r"\bcampo\b"
SHOW_RE = os.getenv("SHOW_REGEX") or r"11/12/2026"
SECTOR_LABEL = os.getenv("SECTOR_LABEL") or "Campo"
STATE_FILE = Path(os.getenv("STATE_FILE") or "docs/status.json")
ERROR_ALERT_AFTER = int(os.getenv("ERROR_ALERT_AFTER") or 9)

# Estados que no dicen nada sobre Campo: nunca cambian el último estado conocido.
UNKNOWN_STATES = ("QUEUE", "BLOCKED", "NOT_FOUND", "ERROR")

QUEUE_RE = r"sala de espera|waiting room|fila virtual|est[aá]s en (la )?(cola|fila)|you are in (the )?(line|queue)"
BLOCK_RE = (
    r"request blocked|request could not be satisfied|access denied|acceso denegado|just a moment"
    r"|verify you are human|human verification|verifica que eres|attention required"
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
PAGE_WAIT_SECONDS = 40


def _has(pattern, text):
    return re.search(pattern, text or "", re.I) is not None


# ---------------------------------------------------------------- Interpretador

def extract_shows(html):
    """Devuelve la lista de funciones embebida en la página, o [] si no está."""
    decoder = json.JSONDecoder()
    for m in re.finditer(r'"shows"\s*:\s*(?=\[)', html or ""):
        try:
            shows, _ = decoder.raw_decode(html, m.end())
        except ValueError:
            continue
        shows = [s for s in shows if isinstance(s, dict) and isinstance(s.get("sectors"), list)]
        if shows:
            return shows
    return []


def _show_date(show):
    return f"{show.get('name') or ''} {show.get('startDateFormat') or ''}"


def evaluate(html, text="", http_status=None):
    """Devuelve (estado, detalle): AVAILABLE, SOLD_OUT, QUEUE, BLOCKED o NOT_FOUND.

    Solo responde AVAILABLE o SOLD_OUT con un dato explícito de la ticketera.
    """
    shows = extract_shows(html)
    if not shows:
        if http_status in (401, 403, 405, 429) or _has(BLOCK_RE, text):
            return "BLOCKED", f"La ticketera bloqueó esta revisión (HTTP {http_status or '?'})."
        if _has(QUEUE_RE, text):
            return "QUEUE", "La página muestra una sala de espera."
        return "NOT_FOUND", f"La página no trae datos de sectores (HTTP {http_status or '?'})."

    shows = [s for s in shows if _has(SHOW_RE, _show_date(s))]
    if not shows:
        return "NOT_FOUND", "No encontré la función buscada en la página."

    sectors = [x for s in shows for x in s["sectors"]
               if isinstance(x, dict) and _has(SECTOR_RE, x.get("name"))]
    if not sectors:
        return "NOT_FOUND", f"{SECTOR_LABEL} no figura entre los sectores de la función."

    rates = [(x["name"], r) for x in sectors for r in (x.get("rates") or []) if isinstance(r, dict)]
    flags = [r.get("available") for _, r in rates]
    if any(f is True for f in flags):
        names = sorted({n for n, r in rates if r.get("available") is True})
        return "AVAILABLE", f"Disponible: {', '.join(names)}."
    if flags and all(f is False for f in flags):
        return "SOLD_OUT", f"{', '.join(sorted({n for n, _ in rates}))}: sin entradas disponibles."
    return "NOT_FOUND", f"La página no informa la disponibilidad de {SECTOR_LABEL}."


# ------------------------------------------------------------------- Consultor

def fetch_page(url):
    """Abre la página con un navegador y devuelve (html, texto, código HTTP)."""
    from playwright.sync_api import Error as PWError, sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(channel=os.getenv("BROWSER_CHANNEL") or None)
        try:
            ctx = browser.new_context(
                locale="es-AR",
                timezone_id="America/Argentina/Buenos_Aires",
                user_agent=USER_AGENT,
                viewport={"width": 1366, "height": 900},
            )
            page = ctx.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            status = resp.status if resp else None
            html = text = ""
            deadline = time.monotonic() + PAGE_WAIT_SECONDS
            while True:
                try:
                    html, text = page.content(), page.inner_text("body")
                except PWError:  # la página está navegando o recargando
                    pass
                # Un 403 es definitivo: no se insiste, se espera a la próxima corrida.
                if extract_shows(html) or status == 403 or time.monotonic() > deadline:
                    break
                page.wait_for_timeout(1000)
            Path("debug.txt").write_text(f"HTTP {status}\n\n{text}", encoding="utf-8")
            try:
                page.screenshot(path="debug.png")
            except PWError:
                pass
            return html, text, status
        finally:
            browser.close()


# ------------------------------------------------------------------ Notificador

def notify(title, message, priority="urgent", click=None):
    """Push por ntfy. El título va en ASCII porque viaja en un header HTTP."""
    import requests

    server = (os.getenv("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    headers = {"Title": title, "Priority": priority, "Tags": "tickets,rotating_light"}
    if click:
        headers["Click"] = click
        headers["Actions"] = f"view, Abrir, {click}"
    for attempt in range(3):
        try:
            resp = requests.post(
                f"{server}/{os.environ['NTFY_TOPIC'].strip()}",
                data=message.encode("utf-8"),
                headers=headers,
                timeout=20,
            )
            resp.raise_for_status()
            return
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(5)


def page_url():
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


# ------------------------------------------------------------- Memoria y decisor

def load_status():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}  # primera corrida; un archivo corrupto, en cambio, tiene que fallar a la vista


def save_status(status):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")


def update_status(prev, state, detail, now):
    """Calcula el nuevo estado y si corresponde avisar (None | AVAILABLE | BROKEN).

    Avisa UNA vez por apertura: cuando Campo pasa de agotado (o desconocido) a disponible.
    Bloqueos, colas y errores no cambian el último estado conocido, así que nunca
    provocan un aviso repetido.
    """
    last_known = prev.get("last_known")
    errors = prev.get("errors", 0)
    error_alerted = prev.get("error_alerted", False)
    history = list(prev.get("history", []))
    changed_at = prev.get("changed_at")
    last_ok_at = prev.get("last_ok_at")
    alert = None

    if state in UNKNOWN_STATES:
        errors += 1
        if errors >= ERROR_ALERT_AFTER and not error_alerted:
            alert = "BROKEN"
    else:
        errors, error_alerted, last_ok_at = 0, False, now
        if state != last_known:
            if state == "AVAILABLE":
                alert = "AVAILABLE"
            history.insert(0, {"state": state, "at": now, "detail": detail})
            last_known, changed_at = state, now

    return {
        "sector": SECTOR_LABEL,
        "state": state,
        "detail": detail,
        "last_known": last_known,
        "checked_at": now,
        "last_ok_at": last_ok_at,
        "changed_at": changed_at,
        "errors": errors,
        "error_alerted": error_alerted,
        "checks": prev.get("checks", 0) + 1,
        "checks_ok": prev.get("checks_ok", 0) + (state not in UNKNOWN_STATES),
        "url": os.getenv("TICKET_URL", "").strip(),
        "history": history[:30],
    }, alert


def send_alert(alert, detail, prev, status):
    """Envía el aviso. Si falla, deja la memoria como estaba para reintentar en la próxima."""
    url = os.getenv("TICKET_URL", "").strip()
    try:
        if alert == "AVAILABLE":
            notify(f"Se liberaron entradas de {SECTOR_LABEL.upper()}",
                   f"{detail}\nEntrá YA a comprar.", "urgent", url)
        elif alert == "BROKEN":
            notify("El monitor no puede leer la pagina",
                   f"Falló {status['errors']} veces seguidas. Mirá la página de estado.", "default", page_url())
            status["error_alerted"] = True
        print(f"Aviso enviado: {alert}")
    except Exception as exc:  # no imprimir el mensaje: puede incluir el canal secreto
        print(f"::error::No se pudo enviar el aviso: {type(exc).__name__}")
        if alert == "AVAILABLE":
            for key in ("last_known", "changed_at"):
                status[key] = prev.get(key)
            status["history"] = list(prev.get("history", []))


def main(argv):
    if "--test" in argv:
        notify("Monitor de entradas: prueba", "Si ves esto, los avisos funcionan.",
               "default", os.getenv("TICKET_URL", "").strip())
        print("Notificación de prueba enviada.")
        return 0

    url = os.environ["TICKET_URL"].strip()
    try:
        state, detail = evaluate(*fetch_page(url))
    except Exception as exc:
        msg = str(exc).replace(url, "<URL>")[:300]
        state, detail = "ERROR", f"No pude leer la página: {type(exc).__name__}"
        print(f"ERROR leyendo la página: {type(exc).__name__}: {msg}")
    print(f"Estado: {state} | {detail}")

    if "--check" in argv:
        return 2 if state in UNKNOWN_STATES else 0

    prev = load_status()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    status, alert = update_status(prev, state, detail, now)
    if alert:
        send_alert(alert, detail, prev, status)
    save_status(status)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
