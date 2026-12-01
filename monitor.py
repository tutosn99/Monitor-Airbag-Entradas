#!/usr/bin/env python3
"""Monitor de entradas.

Abre la página de la ticketera, mira SOLO el sector buscado (por defecto "Campo")
y manda una notificación push por ntfy cuando deja de figurar como agotado.
No compra nada: solo avisa.

Configuración por variables de entorno (solo las dos primeras son obligatorias):
  TICKET_URL      link de la página del concierto
  NTFY_TOPIC      nombre (secreto) del canal de ntfy al que te suscribiste
  SECTOR_REGEX    sector a vigilar              (default: \\bcampo\\b)
  SOLD_OUT_REGEX  textos que significan agotado (default: agotad|sold out|...)
  CLICK_STEPS     lista JSON de pasos previos, p. ej. ["Comprar", "Sábado 12"]
                  (texto a clickear, o "css=.mi-selector")
  ROW_SELECTOR    selector CSS de cada fila de sector, si el texto plano no alcanza
  WINDOW_LINES    líneas a mirar debajo del nombre del sector (default: 3)
  NTFY_SERVER     servidor ntfy (default: https://ntfy.sh)
  SECTOR_LABEL    nombre del sector para avisos y página (default: Campo)
  STATE_FILE      archivo de estado (default: docs/status.json)

Uso:
  python monitor.py           # chequea, avisa si se liberaron y guarda el estado
  python monitor.py --check   # chequea e imprime el resultado, sin avisar
  python monitor.py --test    # manda una notificación de prueba

Avisa una sola vez cuando el sector se libera (no en cada chequeo) y guarda el estado en
docs/status.json, que muestra la página web (docs/index.html).

Código de salida: 0 en modo normal (los errores quedan en la página de estado);
con --check, 2 si no pudo leer la página.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

SECTOR_RE = os.getenv("SECTOR_REGEX") or r"\bcampo\b"
SOLD_OUT_RE = os.getenv("SOLD_OUT_REGEX") or (
    r"agotad|sold\s*out|sin\s+(disponibilidad|stock|entradas|lugares)"
    r"|no\s+hay\s+(entradas|disponibilidad)|no\s+disponible|completo"
)
# Marcas de que el sector está a la venta (si aparecen antes que una de "agotado").
AVAILABLE_RE = os.getenv("AVAILABLE_REGEX") or r"ubicaci[oó]n\s+libre|\bcomprar\b|\bquedan\b|últimas|ultimas|\bdisponible\b"
# Señales de sala de espera / cola virtual: suelen aparecer cuando abre la venta.
QUEUE_RE = r"sala de espera|waiting room|fila virtual|est[aá]s en (la )?(cola|fila)|you are in (the )?(line|queue)"
# Señales de que la página nos bloqueó o muestra un desafío.
BLOCK_RE = r"just a moment|un momento|verify you are human|verifica que eres|access denied|acceso denegado|captcha|attention required"

# Encabezado de la lista de sectores. La lista solo muestra sectores con entradas.
LIST_RE = r"seleccionar sector"

ROW_SELECTOR = os.getenv("ROW_SELECTOR", "")
WINDOW = int(os.getenv("WINDOW_LINES") or 3)
CLICK_STEPS = json.loads(os.getenv("CLICK_STEPS") or "[]")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def _has(pattern, text):
    return re.search(pattern, text, re.I) is not None


def sector_statuses(text, rows=()):
    """Devuelve [(estado, descripción)] por cada aparición del sector.

    estado = "AVAILABLE" | "SOLD_OUT". Disponible solo con una marca positiva
    (p. ej. "Ubicación libre" o "Comprar") cerca del nombre del sector.
    Sin marca positiva se considera agotado: así el nombre del sector en el mapa
    (un rótulo gris, sin entradas) no dispara un aviso falso.
    """
    found = []
    if rows:  # cada fila ya es "un sector": se evalúa completa
        for row in rows:
            if _has(SECTOR_RE, row):
                ok = _has(AVAILABLE_RE, row) and not _has(SOLD_OUT_RE, row)
                found.append(("AVAILABLE" if ok else "SOLD_OUT", " | ".join(row.split())[:120]))
        return found

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        if not _has(SECTOR_RE, line):
            continue
        state, last = "SOLD_OUT", i
        for j in range(i, min(i + WINDOW, len(lines))):
            if j > i and _has(SECTOR_RE, lines[j]):  # arranca otro sector tipo "Campo X"
                break
            last = j
            if _has(SOLD_OUT_RE, lines[j]):
                state = "SOLD_OUT"
                break
            if _has(AVAILABLE_RE, lines[j]):
                state = "AVAILABLE"
                break
        found.append((state, " | ".join(lines[i : last + 1])[:120]))
    return found


def evaluate(text, rows=()):
    """Devuelve (estado, detalle). Estados: AVAILABLE, SOLD_OUT, QUEUE, BLOCKED, NOT_FOUND."""
    found = sector_statuses(text, rows)
    available = [d for s, d in found if s == "AVAILABLE"]
    if available:
        return "AVAILABLE", " // ".join(available)
    if found:
        return "SOLD_OUT", " // ".join(d for _, d in found)
    if _has(LIST_RE, text):
        return "SOLD_OUT", "Campo no aparece entre los sectores disponibles."
    if _has(QUEUE_RE, text):
        return "QUEUE", "La página muestra una sala de espera / cola."
    if _has(BLOCK_RE, text):
        return "BLOCKED", "La página muestra un desafío anti-bot o acceso denegado."
    return "NOT_FOUND", "No encontré el sector en la página (¿cambió el diseño o faltan pasos de navegación?)."


def _settle(page):
    from playwright.sync_api import TimeoutError as PWTimeout

    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except PWTimeout:
        pass
    page.wait_for_timeout(1500)


def fetch_page(url):
    """Abre la página con un navegador real, hace los pasos previos y devuelve (texto, filas)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            ctx = browser.new_context(
                locale="es-AR",
                timezone_id="America/Argentina/Buenos_Aires",
                user_agent=USER_AGENT,
                viewport={"width": 1366, "height": 900},
            )
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            _settle(page)
            for step in CLICK_STEPS:
                if step.startswith("css="):
                    page.locator(step[4:]).first.click(timeout=15000)
                else:
                    page.get_by_text(re.compile(step, re.I)).first.click(timeout=15000)
                _settle(page)
            text = page.inner_text("body")
            rows = [r.inner_text() for r in page.locator(ROW_SELECTOR).all()] if ROW_SELECTOR else []
            Path("debug.txt").write_text(text, encoding="utf-8")
            page.screenshot(path="debug.png", full_page=True)
            return text, rows
        finally:
            browser.close()


def notify(title, message, priority="urgent", click=None):
    """Push por ntfy. El título va en ASCII porque viaja en un header HTTP."""
    server = os.getenv("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    headers = {"Title": title, "Priority": priority, "Tags": "tickets,rotating_light"}
    if click:
        headers["Click"] = click
    resp = requests.post(
        f"{server}/{os.environ['NTFY_TOPIC']}",
        data=message.encode("utf-8"),
        headers=headers,
        timeout=20,
    )
    resp.raise_for_status()


STATE_FILE = Path(os.getenv("STATE_FILE") or "docs/status.json")
SECTOR_LABEL = os.getenv("SECTOR_LABEL") or "Campo"
ERROR_STATES = ("BLOCKED", "NOT_FOUND", "ERROR")
ERROR_ALERT_AFTER = int(os.getenv("ERROR_ALERT_AFTER") or 3)  # 3 fallas seguidas = 1 hora


def page_url():
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return None
    owner, name = repo.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def load_status():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_status(status):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")


def update_status(prev, state, detail, now):
    """Calcula el nuevo estado y si corresponde avisar.

    Avisa UNA vez por apertura: cuando Campo pasa de agotado (o desconocido) a disponible.
    Los errores pasajeros no borran lo último conocido, así que no generan avisos repetidos.
    Devuelve (nuevo_estado, alerta) con alerta en None | AVAILABLE | QUEUE | BROKEN.
    """
    last_known = prev.get("last_known")
    errors = prev.get("errors", 0)
    error_alerted = prev.get("error_alerted", False)
    history = list(prev.get("history", []))
    alert = None

    if state in ERROR_STATES:
        errors += 1
        if errors >= ERROR_ALERT_AFTER and not error_alerted:
            alert = "BROKEN"
    else:
        errors, error_alerted = 0, False
        if state == "AVAILABLE" and last_known != "AVAILABLE":
            alert = "AVAILABLE"
        elif state == "QUEUE" and last_known not in ("QUEUE", "AVAILABLE"):
            alert = "QUEUE"
        if state != last_known:
            history.insert(0, {"state": state, "at": now, "detail": detail})
        last_known = state

    new = {
        "sector": SECTOR_LABEL,
        "state": state,
        "detail": detail,
        "last_known": last_known,
        "checked_at": now,
        "changed_at": prev.get("changed_at") if prev.get("state") == state else now,
        "errors": errors,
        "error_alerted": error_alerted,
        "url": os.getenv("TICKET_URL", ""),
        "history": history[:30],
    }
    return new, alert


def send_alert(alert, detail, prev, status):
    url = os.getenv("TICKET_URL")
    try:
        if alert == "AVAILABLE":
            notify(f"Se liberaron entradas de {SECTOR_LABEL.upper()}",
                   f"{detail}\nEntrá YA a comprar.", "urgent", url)
        elif alert == "QUEUE":
            notify("Sala de espera detectada", "Puede que haya abierto la venta. Revisá ya.", "high", url)
        elif alert == "BROKEN":
            notify("El monitor no puede leer la pagina",
                   f"Falló {status['errors']} veces seguidas. Mirá la página de estado.", "default", page_url())
            status["error_alerted"] = True
        print(f"Aviso enviado: {alert}")
    except Exception as exc:
        # Si el aviso falla, no se marca como enviado: se reintenta en la próxima corrida.
        print(f"ERROR enviando el aviso: {type(exc).__name__}")
        if alert in ("AVAILABLE", "QUEUE"):
            status["last_known"] = prev.get("last_known")


def main(argv):
    if "--test" in argv:
        notify("Monitor de entradas: prueba", "Si ves esto, los avisos funcionan.", priority="default")
        print("Notificación de prueba enviada.")
        return 0

    url = os.environ["TICKET_URL"]
    try:
        text, rows = fetch_page(url)
        state, detail = evaluate(text, rows)
    except Exception as exc:  # no imprimir la URL: en repos públicos el log es público
        msg = str(exc).replace(url, "<URL>")[:300]
        state, detail = "ERROR", f"No pude leer la página: {type(exc).__name__}"
        print(f"ERROR leyendo la página: {type(exc).__name__}: {msg}")
    print(f"Estado: {state} | {detail}")

    if "--check" in argv:  # solo mirar: no avisa ni guarda nada
        return 2 if state in ERROR_STATES else 0

    prev = load_status()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    status, alert = update_status(prev, state, detail, now)
    if alert:
        send_alert(alert, detail, prev, status)
    save_status(status)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
