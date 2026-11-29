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

Uso:
  python monitor.py           # chequea y avisa si hay entradas
  python monitor.py --check   # chequea e imprime el resultado, sin avisar
  python monitor.py --test    # manda una notificación de prueba

Código de salida: 0 = chequeo ok, 2 = no pude leer la página (bloqueo, cambió, error).
"""
import json
import os
import re
import sys
from pathlib import Path

import requests

SECTOR_RE = os.getenv("SECTOR_REGEX") or r"\bcampo\b"
SOLD_OUT_RE = os.getenv("SOLD_OUT_REGEX") or (
    r"agotad|sold\s*out|sin\s+(disponibilidad|stock|entradas|lugares)"
    r"|no\s+hay\s+(entradas|disponibilidad)|no\s+disponible|completo"
)
# Marcas de que el sector está a la venta (si aparecen antes que una de "agotado").
AVAILABLE_RE = r"comprar|agregar|seleccionar|elegir|reservar|disponible|quedan|últimas|ultimas|cantidad"
# Señales de sala de espera / cola virtual: suelen aparecer cuando abre la venta.
QUEUE_RE = r"sala de espera|waiting room|fila virtual|est[aá]s en (la )?(cola|fila)|you are in (the )?(line|queue)"
# Señales de que la página nos bloqueó o muestra un desafío.
BLOCK_RE = r"just a moment|un momento|verify you are human|verifica que eres|access denied|acceso denegado|captcha|attention required"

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

    estado = "AVAILABLE" | "SOLD_OUT". Un sector sin marca de agotado se considera
    disponible: una falsa alarma cuesta un vistazo, un aviso perdido cuesta la entrada.
    """
    found = []
    if rows:  # cada fila ya es "un sector": se evalúa completa
        for row in rows:
            if _has(SECTOR_RE, row):
                state = "SOLD_OUT" if _has(SOLD_OUT_RE, row) else "AVAILABLE"
                found.append((state, " | ".join(row.split())[:120]))
        return found

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        if not _has(SECTOR_RE, line):
            continue
        state, last = "AVAILABLE", i
        for j in range(i, min(i + WINDOW, len(lines))):
            if j > i and _has(SECTOR_RE, lines[j]):  # arranca otro sector tipo "Campo X"
                break
            last = j
            if _has(SOLD_OUT_RE, lines[j]):
                state = "SOLD_OUT"
                break
            if _has(AVAILABLE_RE, lines[j]):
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


def main(argv):
    if "--test" in argv:
        notify("Monitor de entradas: prueba", "Si ves esto, los avisos funcionan.", priority="default")
        print("Notificación de prueba enviada.")
        return 0

    url = os.environ["TICKET_URL"]
    try:
        text, rows = fetch_page(url)
    except Exception as exc:  # no imprimir la URL: en repos públicos el log es público
        msg = str(exc).replace(url, "<URL>")[:300]
        print(f"ERROR leyendo la página: {type(exc).__name__}: {msg}")
        return 2

    state, detail = evaluate(text, rows)
    print(f"Estado: {state} | {detail}")

    if "--check" in argv:
        return 2 if state in ("BLOCKED", "NOT_FOUND") else 0
    if state == "AVAILABLE":
        notify("Entradas de CAMPO: posible disponibilidad", f"{detail}\nEntrá YA a comprar.", "urgent", url)
    elif state == "QUEUE":
        notify("Sala de espera detectada", "Puede que haya abierto la venta. Revisá ya.", "high", url)
    return 2 if state in ("BLOCKED", "NOT_FOUND") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
