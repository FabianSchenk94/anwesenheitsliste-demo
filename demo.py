"""Demo ohne Server (GitHub Pages): dienstplan.py läuft per Pyodide im Browser, mit erfundenen Namen.

Echte Namen stehen nie im Repo. Die Oberfläche legt sie aus dem Link (#namen=…) als namen.json ab,
den Link erzeugt `python3 demo.py --link` aus der lokalen dienstplan.db.

index.html lädt diese Datei nur im Demo-Modus. Die Daten liegen im Arbeitsspeicher;
nach dem Neuladen der Seite ist der Ausgangsstand zurück. Es werden keine E-Mails verschickt.
"""
import base64
import json
import os
import sqlite3
import sys
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import dienstplan as d

# Name, Vorname, Stunden am Tag, feste freie Tage (0 = Montag … 4 = Freitag)
LEUTE = (
    ("Albrecht", "Jonas", 8, ""), ("Brandt", "Miriam", 8, ""), ("Celik", "Deniz", 8, ""),
    ("Dorn", "Katharina", 8, "4"), ("Engel", "Tobias", 8, ""), ("Friedrich", "Leonie", 8, ""),
    ("Günther", "Markus", 8, ""), ("Hahn", "Sophie", 6, "2"), ("Ilić", "Marko", 8, ""),
    ("Jansen", "Carla", 4, ""), ("Köhler", "Henrik", 8, "0"), ("Lorenz", "Anna", 8, ""),
    ("Maurer", "Felix", 8, ""),
)

DEMO_URL = "https://fabianschenk94.github.io/anwesenheitsliste-demo/"

if __name__ == "__main__" and "--link" in sys.argv:
    # Nur lesend; Adressen, Handynummern und Abwesenheiten bleiben draußen.
    db = sqlite3.connect(f"file:{d.ORDNER / 'dienstplan.db'}?mode=ro", uri=True)
    leute = [list(z) for z in db.execute("SELECT name, vorname, stunden, frei_tage FROM mitarbeiter "
                                         "WHERE ticket=1 AND aktiv=1 ORDER BY name, vorname")]
    roh = json.dumps(leute, ensure_ascii=False, separators=(",", ":")).encode()
    print(DEMO_URL + "#namen=" + base64.urlsafe_b64encode(roh).decode().rstrip("="))
    sys.exit()

if os.path.exists("namen.json"):
    leute = json.load(open("namen.json", encoding="utf-8"))
    if not isinstance(leute, list) or not 1 <= len(leute) <= 100 or not all(isinstance(z, list) and len(z) == 4 for z in leute):
        raise ValueError("Die Namen im Link sind beschädigt")
    LEUTE = tuple(tuple(z) for z in leute)

d.DB = d.oeffne(":memory:")
for name, vorname, stunden, frei in LEUTE:
    d.speichere_ma(d.DB, {"name": name, "vorname": vorname, "stunden": stunden, "ticket": True, "frei_tage": frei})
d.planen(d.DB)

# Zwei Beispiele, damit die Liste nicht leer aussieht: eine Abgabe nach Uhrzeit und eine Woche Urlaub.
heute = date.today()
dienst = d.DB.execute("SELECT datum, ma_id FROM ticket WHERE datum > ? AND stunden = 8 ORDER BY datum",
                      (heute.isoformat(),)).fetchone()
d.tauschen(d.DB, {"ma_id": dienst["ma_id"], "datum": dienst["datum"], "grund": "Termin",
                  "ersatz": 3 if dienst["ma_id"] == 1 else 1, "von": "12:15", "bis": "15:30"})
montag = heute + timedelta(days=7 - heute.weekday())
d.eintragen(d.DB, {"ma_ids": [2], "daten": [(montag + timedelta(days=i)).isoformat() for i in range(5)],
                   "status": "urlaub", "grund": "Urlaub"})


def anfrage(pfad: str, body: str) -> str:
    """Beantwortet eine Anfrage der Oberfläche wie der Server: JSON aus Statuscode und Antwort."""
    url = urlparse(pfad)
    if url.path != "/api/zustand":
        return json.dumps(d.aendern(d.DB, url.path, json.loads(body)))
    q = parse_qs(url.query)
    with d.SPERRE:
        return json.dumps([200, d.zustand(d.DB, date.fromisoformat(q["von"][0]), date.fromisoformat(q["bis"][0]))])
