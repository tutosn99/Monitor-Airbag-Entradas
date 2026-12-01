"""Pruebas sin red del interpretador y del decisor: python -m unittest discover tests"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor as m  # noqa: E402


def sector(name, *rates):
    # "available": True a nivel sector, como lo publica la ticketera incluso agotado.
    return {"name": name, "available": True, "rates": [{"name": name, "available": r} for r in rates]}


def html(*sectors, date="11/12/2026 21:00"):
    shows = [{"id": 1, "name": date, "available": True, "sectors": list(sectors)}]
    return '<script>App({"x":"}]","shows":[]});App({"event":{"shows":' + json.dumps(shows) + ',"y":1}});</script>'


PLATEA = sector("Sivori Alta", True)


class Evaluate(unittest.TestCase):
    def state(self, *a, **k):
        return m.evaluate(*a, **k)[0]

    def test_agotado_aunque_el_sector_diga_available(self):
        self.assertEqual(self.state(html(PLATEA, sector("Campo General", False))), "SOLD_OUT")

    def test_disponible(self):
        self.assertEqual(self.state(html(PLATEA, sector("Campo General", True))), "AVAILABLE")
        self.assertEqual(self.state(html(sector("Campo General", False, True))), "AVAILABLE")

    def test_otro_sector_no_cuenta(self):
        self.assertEqual(self.state(html(PLATEA)), "NOT_FOUND")

    def test_otra_fecha_no_cuenta(self):
        self.assertEqual(self.state(html(sector("Campo General", True), date="12/12/2026 21:00")), "NOT_FOUND")

    def test_dato_faltante_no_es_agotado(self):
        self.assertEqual(self.state(html(sector("Campo General"))), "NOT_FOUND")
        self.assertEqual(self.state(html(sector("Campo General", None))), "NOT_FOUND")
        self.assertEqual(self.state(html(sector("Campo General", False, None))), "NOT_FOUND")

    def test_bloqueo_real_de_cloudfront(self):
        text = "403 ERROR\nThe request could not be satisfied.\nRequest blocked."
        self.assertEqual(self.state("<html></html>", text, 403), "BLOCKED")
        self.assertEqual(self.state("<html></html>", text, None), "BLOCKED")

    def test_cola_vacio_y_json_cortado(self):
        self.assertEqual(self.state("", "Estás en la fila", 200), "QUEUE")
        self.assertEqual(self.state("", "", 200), "NOT_FOUND")
        self.assertEqual(self.state(html(sector("Campo General", True))[:120], "", 200), "NOT_FOUND")


class Decide(unittest.TestCase):
    def run_states(self, *states):
        prev, alerts = {}, []
        for i, s in enumerate(states):
            prev, alert = m.update_status(prev, s, "", str(i))
            if alert == "BROKEN":
                prev["error_alerted"] = True
            alerts.append(alert)
        return prev, alerts

    def test_un_aviso_por_apertura(self):
        _, a = self.run_states("SOLD_OUT", "AVAILABLE", "AVAILABLE", "SOLD_OUT", "AVAILABLE")
        self.assertEqual(a, [None, "AVAILABLE", None, None, "AVAILABLE"])

    def test_estados_no_determinables_no_repiten_aviso(self):
        for s in m.UNKNOWN_STATES:
            _, a = self.run_states("SOLD_OUT", "AVAILABLE", s, "AVAILABLE")
            self.assertEqual(a, [None, "AVAILABLE", None, None], s)

    def test_apertura_detectada_despues_de_un_bloqueo(self):
        _, a = self.run_states("SOLD_OUT", "BLOCKED", "AVAILABLE")
        self.assertEqual(a[-1], "AVAILABLE")

    def test_error_sostenido_avisa_una_vez(self):
        _, a = self.run_states(*["BLOCKED"] * (m.ERROR_ALERT_AFTER + 5))
        self.assertEqual(a.count("BROKEN"), 1)
        self.assertEqual(a.index("BROKEN"), m.ERROR_ALERT_AFTER - 1)

    def test_historial_y_contadores(self):
        s, _ = self.run_states("SOLD_OUT", "BLOCKED", "SOLD_OUT", "AVAILABLE")
        self.assertEqual([h["state"] for h in s["history"]], ["AVAILABLE", "SOLD_OUT"])
        self.assertEqual((s["checks"], s["checks_ok"], s["changed_at"]), (4, 3, "3"))

    def test_si_falla_el_aviso_se_reintenta(self):
        prev, _ = self.run_states("SOLD_OUT")
        status, alert = m.update_status(prev, "AVAILABLE", "", "9")
        with mock.patch.object(m, "notify", side_effect=RuntimeError), mock.patch("builtins.print"):
            m.send_alert(alert, "", prev, status)
        self.assertEqual(status["history"], prev["history"])
        self.assertEqual(m.update_status(status, "AVAILABLE", "", "10")[1], "AVAILABLE")


if __name__ == "__main__":
    unittest.main()
