#!/usr/bin/env python3
"""Anwesenheitsliste mit fairer Zuteilung der SNOW-Dienste (ServiceNow, 8:00 bis 16:30 Uhr).

Start:      python3 dienstplan.py          ->  http://<server>:8792
Selbsttest: python3 dienstplan.py --selftest
Braucht nur Python 3, keine weiteren Pakete. Daten liegen in dienstplan.db daneben.

E-Mails mit Kalendereintrag zum SNOW-Dienst gehen nur raus, wenn beim Start diese Umgebungsvariablen gesetzt sind:
  DIENSTPLAN_SMTP=mailserver.firma.de:25   DIENSTPLAN_ABSENDER=snow-dienst@firma.de
  (falls der Mailserver eine Anmeldung verlangt: DIENSTPLAN_SMTP_USER und DIENSTPLAN_SMTP_PASS)
"""
import json
import os
import re
import smtplib
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PORT = 8792
ORDNER = Path(__file__).parent
TICKET_STUNDEN = 8
# Die nächsten 4 Wochen stehen fest: Nur dafür gehen Kalender-Mails raus, und sie bleiben, wenn sich die Besetzung ändert.
FEST_TAGE = 28
STATUS = {"dienst", "abwesend", "urlaub", "krank", "frei", "wunschfrei", "termin",
          "schulung", "ganztagstermin", "gleitzeit"}  # alles außer "dienst" sperrt den SNOW-Dienst
# shortcut: nur bundesweite Feiertage; regionale hier als "MM-TT" ergänzen, z. B. ("01-06", "11-01")
EXTRA_FEIERTAGE: tuple[str, ...] = ()
SMTP = os.environ.get("DIENSTPLAN_SMTP", "")  # leer = es wird nichts verschickt
ABSENDER = os.environ.get("DIENSTPLAN_ABSENDER", "")
SMTP_USER, SMTP_PASS = os.environ.get("DIENSTPLAN_SMTP_USER", ""), os.environ.get("DIENSTPLAN_SMTP_PASS", "")
TAG = (8 * 60, 16 * 60 + 30)  # der SNOW-Dienst geht von 8:00 bis 16:30 Uhr, gerechnet in Minuten seit Mitternacht
MAIL_ABSTAND = 300  # Sekunden; wer eine Änderung innerhalb dieser Zeit zurücknimmt, löst keine E-Mail aus
WOCHENTAGE = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")

SPERRE = threading.Lock()
DB: sqlite3.Connection = None  # type: ignore[assignment]


def oeffne(pfad: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(pfad, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS mitarbeiter (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, vorname TEXT NOT NULL DEFAULT '',
            stunden REAL NOT NULL DEFAULT 8, ticket INTEGER NOT NULL DEFAULT 0,
            frei_tage TEXT NOT NULL DEFAULT '',  -- feste freie Wochentage, Mo=0 … Fr=4, z. B. '04'
            start_h REAL NOT NULL DEFAULT 0, aktiv INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS eintrag (
            ma_id INTEGER, datum TEXT, status TEXT, PRIMARY KEY (ma_id, datum));
        CREATE TABLE IF NOT EXISTS ticket (
            datum TEXT, ma_id INTEGER, stunden REAL, PRIMARY KEY (datum, ma_id));
        CREATE TABLE IF NOT EXISTS verschiebung (
            id INTEGER PRIMARY KEY, datum TEXT, ma_id INTEGER, grund TEXT);
        CREATE TABLE IF NOT EXISTS einstellung (name TEXT PRIMARY KEY, wert TEXT);
        CREATE TABLE IF NOT EXISTS gemeldet (  -- was schon per E-Mail im Kalender steht; stunden 0 = abgesagt
            ma_id INTEGER, datum TEXT, stunden REAL, seq INTEGER, PRIMARY KEY (ma_id, datum));
    """)
    for tabelle in ("ticket", "gemeldet"):  # Uhrzeiten als JSON [[von, bis], …] in Minuten; leer = keine festgelegt
        if "zeiten" not in [s[1] for s in db.execute(f"PRAGMA table_info({tabelle})")]:
            db.execute(f"ALTER TABLE {tabelle} ADD COLUMN zeiten TEXT")
    spalten = [s[1] for s in db.execute("PRAGMA table_info(mitarbeiter)")]
    for spalte in ("email", "handy"):
        if spalte not in spalten:
            db.execute(f"ALTER TABLE mitarbeiter ADD COLUMN {spalte} TEXT NOT NULL DEFAULT ''")
    if "vorher" not in [s[1] for s in db.execute("PRAGMA table_info(verschiebung)")]:
        db.execute("ALTER TABLE verschiebung ADD COLUMN vorher TEXT")  # Dienste vor der Änderung, zum Zurücknehmen
    return db


def einstellung(db: sqlite3.Connection, name: str) -> str:
    r = db.execute("SELECT wert FROM einstellung WHERE name=?", (name,)).fetchone()
    return r[0] if r else ""


@lru_cache
def feiertage(jahr: int) -> frozenset[date]:
    a, b, c = jahr % 19, jahr // 100, jahr % 100  # Osterformel (Gauß/Butcher)
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    monat, tag = divmod(h + l - 7 * m + 114, 31)
    ostern = date(jahr, monat, tag + 1)
    fest = ("01-01", "05-01", "10-03", "12-25", "12-26", *EXTRA_FEIERTAGE)
    # Karfreitag, Ostermontag, Himmelfahrt, Pfingstmontag
    return frozenset({date(jahr, int(x[:2]), int(x[3:])) for x in fest}
                     | {ostern + timedelta(n) for n in (-2, 1, 39, 50)})


def arbeitstag(d: date) -> bool:
    return d.weekday() < 5 and d not in feiertage(d.year)


def plan_tage(heute: date) -> int:
    """So viele Tage ab heute sind eingeteilt: immer bis zum Ende des nächsten Kalenderjahres.
    Die Jahresansicht ist damit für das laufende und das nächste Jahr nie halb leer."""
    return (date(heute.year + 1, 12, 31) - heute).days + 1


def gewicht(stunden: float) -> float:
    """Fairer Anteil am SNOW-Dienst: alle gleich viele Stunden, nur wer weniger als einen
    vollen Dienst am Tag arbeitet, entsprechend weniger. Feste freie Tage ändern nichts."""
    return min(stunden, TICKET_STUNDEN)


def voll(m: sqlite3.Row) -> str:
    return f"{m['name']}, {m['vorname']}".rstrip(", ")


def verfuegbar(m: sqlite3.Row, d: date, status: str | None) -> bool:
    if not (m["aktiv"] and m["ticket"]):
        return False
    if status:  # "Dienst" hebt auch einen festen freien Tag auf
        return status == "dienst"
    return str(d.weekday()) not in m["frei_tage"]


def planen(db: sqlite3.Connection, heute: date | None = None) -> None:
    """Füllt jeden Arbeitstag bis zum Planende auf 8 h. Bestehende Zuteilungen bleiben,
    außer der Eingeteilte ist nicht mehr verfügbar. Es bekommt immer der den Dienst,
    der gemessen an seiner Arbeitszeit bisher am wenigsten gemacht hat."""
    heute = heute or date.today()
    ma = {m["id"]: m for m in db.execute("SELECT * FROM mitarbeiter")}
    gew = {i: gewicht(m["stunden"]) for i, m in ma.items()}
    konto = {i: m["start_h"] for i, m in ma.items()}
    letzter: dict[int, str] = {}
    ab = einstellung(db, "stichtag")  # seit dem letzten Zurücksetzen; ältere Dienste zählen nicht mehr
    for t in db.execute("SELECT * FROM ticket ORDER BY datum"):
        if t["datum"] >= ab:
            konto[t["ma_id"]] += t["stunden"]
        letzter[t["ma_id"]] = t["datum"]

    for n in range(plan_tage(heute)):
        d = heute + timedelta(n)
        if not arbeitstag(d):
            continue
        tag = d.isoformat()
        status = {r[0]: r[1] for r in db.execute("SELECT ma_id, status FROM eintrag WHERE datum=?", (tag,))}
        belegt, dabei = 0.0, set()
        for t in db.execute("SELECT * FROM ticket WHERE datum=?", (tag,)).fetchall():
            if verfuegbar(ma[t["ma_id"]], d, status.get(t["ma_id"])):
                belegt += t["stunden"]
                dabei.add(t["ma_id"])
            else:
                db.execute("DELETE FROM ticket WHERE datum=? AND ma_id=?", (tag, t["ma_id"]))
                if tag >= ab:
                    konto[t["ma_id"]] -= t["stunden"]
        frei = sorted((i for i, m in ma.items() if i not in dabei and verfuegbar(m, d, status.get(i))),
                      key=lambda i: (konto[i] / gew[i], letzter.get(i, ""), i))
        for i in frei:
            rest = TICKET_STUNDEN - belegt
            if rest < 0.01:
                break
            h = round(min(ma[i]["stunden"], rest), 2)
            db.execute("INSERT INTO ticket (datum, ma_id, stunden) VALUES (?,?,?)", (tag, i, h))
            if tag >= ab:
                konto[i] += h
            belegt += h
            letzter[i] = tag
    db.commit()


def stand(db: sqlite3.Connection, bis: str = "9999") -> list[dict]:
    """SNOW-Stunden je Mitarbeiter seit dem Stichtag bis einschließlich `bis` (Vorgabe: auch alles Geplante)."""
    ist = {r[0]: r[1] for r in db.execute(
        "SELECT ma_id, SUM(stunden) FROM ticket WHERE datum BETWEEN ? AND ? GROUP BY ma_id",
        (einstellung(db, "stichtag"), bis))}
    return [{"id": m["id"], "name": m["name"], "vorname": m["vorname"], "stunden": ist.get(m["id"], 0),
             "h": m["start_h"] + ist.get(m["id"], 0), "gew": gewicht(m["stunden"])}
            for m in db.execute("SELECT * FROM mitarbeiter WHERE aktiv AND ticket ORDER BY id")]


def konto(db: sqlite3.Connection, bis: str = "9999") -> list[dict]:
    """Saldo = geleistete Stunden minus fairer Anteil. Minus heißt: ist als Nächstes dran."""
    s = stand(db, bis)
    gesamt, summe_gew = sum(k["h"] for k in s), sum(k["gew"] for k in s) or 1
    return [{**k, "saldo": round(k["h"] - gesamt * k["gew"] / summe_gew, 1)} for k in s]


def neu_verteilen(db: sqlite3.Connection, heute: date) -> None:
    """Gibt alle Dienste nach den festen 4 Wochen frei, damit `planen` sie neu verteilt.
    Abgesprochene Tage (Wunschtag, Tausch, Abgabe, Vertretung) bleiben, wie sie sind."""
    abgesprochen = {d for v in db.execute("SELECT datum, vorher FROM verschiebung").fetchall()
                    for d in (v["datum"], *json.loads(v["vorher"] or "{}"))}
    spaeter = {r[0] for r in db.execute("SELECT DISTINCT datum FROM ticket WHERE datum>=?",
                                        ((heute + timedelta(FEST_TAGE)).isoformat(),))}
    db.executemany("DELETE FROM ticket WHERE datum=?", [(d,) for d in spaeter - abgesprochen])


def speichere_ma(db: sqlite3.Connection, e: dict, heute: date | None = None) -> None:
    name, vorname = str(e.get("name", "")).strip()[:80], str(e.get("vorname", "")).strip()[:80]
    stunden = float(e.get("stunden", 8))
    frei = "".join(sorted(set(str(e.get("frei_tage", "")))))
    ticket, aktiv = int(bool(e.get("ticket"))), int(bool(e.get("aktiv", True)))
    if not name or not 0 < stunden <= 24 or set(frei) - set("01234"):
        raise ValueError("Name fehlt oder Stunden/freie Tage ungültig")
    alt = db.execute("SELECT * FROM mitarbeiter WHERE id=?", (e.get("id"),)).fetchone()
    if e.get("id") and not alt:
        raise ValueError("Mitarbeiter unbekannt")
    # fehlt die Angabe in der Anfrage, bleibt der gespeicherte Wert
    email = str(e.get("email", alt["email"] if alt else "") or "").strip()
    handy = str(e.get("handy", alt["handy"] if alt else "") or "").strip()
    if len(email) > 200 or email and not re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", email):
        raise ValueError("E-Mail-Adresse ungültig")
    if not re.fullmatch(r"[0-9 +()/-]{0,40}", handy):
        raise ValueError("Handynummer ungültig: erlaubt sind Ziffern, Leerzeichen und + ( ) / -")
    start = alt["start_h"] if alt else 0
    if (stunden if ticket and aktiv else 0) != (alt["stunden"] if alt and alt["ticket"] and alt["aktiv"] else 0):
        # Kommt jemand dazu, geht jemand oder ändert sich die Arbeitszeit; sonst bekäme ein neuer Kollege bis zum Planende keinen Dienst.
        neu_verteilen(db, heute or date.today())
    if ticket and not (alt and alt["ticket"]):
        # Wer neu in den SNOW-Dienst kommt, startet auf dem Durchschnitt, statt alles nachzuholen.
        andere = [k for k in stand(db) if not alt or k["id"] != alt["id"]]
        schnitt = sum(k["h"] / k["gew"] for k in andere) / len(andere) if andere else 0
        ist = db.execute("SELECT COALESCE(SUM(stunden), 0) FROM ticket WHERE ma_id=? AND datum>=?",
                         (e.get("id"), einstellung(db, "stichtag"))).fetchone()[0]
        start = schnitt * gewicht(stunden) - ist
    werte = (name, vorname, stunden, ticket, frei, start, aktiv, email, handy)
    if alt and alt["email"] != email:
        db.execute("DELETE FROM gemeldet WHERE ma_id=?", (alt["id"],))  # die neue Adresse bekommt alle Termine frisch
    if alt:
        db.execute("UPDATE mitarbeiter SET name=?, vorname=?, stunden=?, ticket=?, frei_tage=?, start_h=?, aktiv=?, "
                   "email=?, handy=? WHERE id=?", (*werte, alt["id"]))
    else:
        db.execute("INSERT INTO mitarbeiter (name, vorname, stunden, ticket, frei_tage, start_h, aktiv, email, handy) "
                   "VALUES (?,?,?,?,?,?,?,?,?)", werte)
    db.commit()


def zuruecksetzen(db: sqlite3.Connection, e: dict, heute: date | None = None) -> None:
    """Nullt SNOW-Konto und Verschiebungsliste: gezählt wird erst wieder ab dem Tag `ab`.
    Die Dienste der festen 4 Wochen bleiben, alles danach wird nach der neuen Zählung verteilt."""
    ab = date.fromisoformat(str(e["ab"])).isoformat()
    letzte = db.execute("SELECT COALESCE(MAX(id), 0) FROM verschiebung").fetchone()[0]
    db.executemany("INSERT OR REPLACE INTO einstellung VALUES (?,?)", [("stichtag", ab), ("versch_ab", str(letzte))])
    db.execute("UPDATE mitarbeiter SET start_h=0")  # das Startguthaben neuer Kollegen galt für die alte Zählung
    neu_verteilen(db, heute or date.today())
    db.commit()


def merke(db: sqlite3.Connection, tage: list[str]) -> str:
    """Die Dienste dieser Tage als JSON {Datum: [[ma_id, stunden, zeiten], …]}, damit sich eine Änderung zurücknehmen lässt."""
    return json.dumps({d: [list(r) for r in db.execute("SELECT ma_id, stunden, zeiten FROM ticket WHERE datum=?", (d,))]
                       for d in tage})


def zuruecknehmen(db: sqlite3.Connection, e: dict, heute: date | None = None) -> None:
    """Löscht eine Meldung aus den verschobenen Diensten und teilt die betroffenen Tage wieder so ein
    wie vor der Änderung. Vergangene Tage bleiben, wie sie waren."""
    heute = heute or date.today()
    v = db.execute("SELECT * FROM verschiebung WHERE id=?", (int(e["id"]),)).fetchone()
    if not v:
        raise ValueError("Meldung unbekannt")
    vorher = json.loads(v["vorher"] or "{}")
    for n in db.execute("SELECT vorher FROM verschiebung WHERE id>? AND vorher IS NOT NULL", (v["id"],)):
        doppelt = sorted(set(json.loads(n["vorher"])) & set(vorher))
        if doppelt:
            raise ValueError(f"Am {date.fromisoformat(doppelt[0]):%d.%m.%Y} gibt es eine neuere Änderung. Bitte erst diese zurücknehmen.")
    ma = {m["id"]: m for m in db.execute("SELECT * FROM mitarbeiter")}
    for d, zeilen in vorher.items():
        tag = date.fromisoformat(d)
        if tag < heute:
            continue
        status = {r[0]: r[1] for r in db.execute("SELECT ma_id, status FROM eintrag WHERE datum=?", (d,))}
        for i, *_ in zeilen:
            if i not in ma or not verfuegbar(ma[i], tag, status.get(i)):
                raise ValueError(f"{voll(ma[i]) if i in ma else 'Der Mitarbeiter'} kann den SNOW-Dienst am {tag:%d.%m.%Y} nicht "
                                 "zurückbekommen, weil er an dem Tag nicht im Haus ist. Bitte erst den Eintrag im Plan entfernen.")
        db.execute("DELETE FROM ticket WHERE datum=?", (d,))
        db.executemany("INSERT INTO ticket VALUES (?,?,?,?)", [(d, *z, None)[:4] for z in zeilen])  # alte Meldungen ohne Uhrzeit
    db.execute("DELETE FROM verschiebung WHERE id=?", (v["id"],))
    planen(db, heute)


def wuenschen(db: sqlite3.Connection, e: dict, heute: date | None = None) -> None:
    """Wunschtag: `ma_id` macht den SNOW-Dienst am `datum`. Wer dort eingeteilt war, wird frei und rückt
    über sein Konto von selbst nach. Der Wunschtag zählt wie jeder andere Dienst."""
    heute = heute or date.today()
    wer, tag = int(e["ma_id"]), date.fromisoformat(str(e["datum"]))
    d = tag.isoformat()
    ma = {m["id"]: m for m in db.execute("SELECT * FROM mitarbeiter")}
    if wer not in ma:
        raise ValueError("Mitarbeiter unbekannt")
    if not (arbeitstag(tag) and heute <= tag <= heute + timedelta(365)):
        raise ValueError("Der Wunschtag muss ein Arbeitstag in den nächsten zwölf Monaten sein")
    status = db.execute("SELECT status FROM eintrag WHERE ma_id=? AND datum=?", (wer, d)).fetchone()
    if not verfuegbar(ma[wer], tag, status and status[0]):
        raise ValueError(f"{voll(ma[wer])} ist am {tag:%d.%m.%Y} nicht im Haus (Eintrag im Plan oder fester freier Tag)")
    bisher = [r[0] for r in db.execute("SELECT ma_id FROM ticket WHERE datum=?", (d,))]
    if bisher == [wer]:
        raise ValueError(f"{voll(ma[wer])} hat den SNOW-Dienst am {tag:%d.%m.%Y} schon")
    vorher = merke(db, [d])
    db.execute("DELETE FROM ticket WHERE datum=?", (d,))
    db.execute("INSERT INTO ticket (datum, ma_id, stunden) VALUES (?,?,?)", (d, wer, min(ma[wer]["stunden"], TICKET_STUNDEN)))
    statt = " und ".join(voll(ma[i]) for i in bisher if i != wer)
    db.execute("INSERT INTO verschiebung (datum, ma_id, grund, vorher) VALUES (?,?,?,?)",
               (d, wer, "Wunschtag" + (f" (statt {statt})" if statt else ""), vorher))
    planen(db, heute)  # füllt den Rest auf, falls der Wünschende weniger als 8 h arbeitet


def std(h: float) -> str:
    return f"{h:g}".replace(".", ",")


def uhr(spannen: list) -> str:
    return " und ".join(f"{a // 60}:{a % 60:02} bis {b // 60}:{b % 60:02} Uhr" for a, b in spannen)


def fenster(von: object, bis: object) -> tuple[int, int]:
    """Liest „12:15“ und „15:30“ als Minuten. Erlaubt sind Viertelstunden innerhalb des SNOW-Dienstes."""
    try:
        a, b = (t.hour * 60 + t.minute for t in (datetime.strptime(str(x), "%H:%M") for x in (von, bis)))
    except ValueError:
        a = b = -1
    if not TAG[0] <= a < b <= TAG[1] or a % 15 or b % 15:
        raise ValueError("Die Uhrzeit muss in Viertelstunden zwischen 8:00 und 16:30 Uhr liegen, das Ende nach dem Anfang")
    return a, b


def vereinen(spannen: list) -> list:
    """Sortiert Zeitspannen und fügt zusammen, was aneinanderstößt."""
    aus: list[list[int]] = []
    for a, b in sorted(spannen):
        if aus and a <= aus[-1][1]:
            aus[-1][1] = max(aus[-1][1], b)
        else:
            aus.append([a, b])
    return aus


def uebergeben(db: sqlite3.Connection, ma: dict, tag: date, von: int, an: int,
               zeit: tuple[int, int] | None = None) -> list | None:
    """Gibt den SNOW-Dienst eines Tages an einen Kollegen. Mit `zeit` (Minuten von, bis) nur diesen Teil des Tages;
    zurück kommen dann die übernommenen Zeitspannen. Gezählt wird nach der Uhr, die Pause bleibt beim Abgebenden.
    Den ganzen Dienst übernimmt der Kollege höchstens mit seinen eigenen Tagesstunden; was dann fehlt, füllt planen() auf."""
    d = tag.isoformat()
    zeile = {r["ma_id"]: r for r in db.execute("SELECT * FROM ticket WHERE datum=?", (d,))}
    h = {i: r["stunden"] for i, r in zeile.items()}
    if von not in h:
        raise ValueError(f"{voll(ma[von])} hat am {tag:%d.%m.%Y} keinen SNOW-Dienst")
    if an not in ma or an == von:
        raise ValueError("Bitte einen anderen Kollegen auswählen")
    status = db.execute("SELECT status FROM eintrag WHERE ma_id=? AND datum=?", (an, d)).fetchone()
    if not verfuegbar(ma[an], tag, status and status[0]):
        raise ValueError(f"{voll(ma[an])} kann den SNOW-Dienst am {tag:%d.%m.%Y} nicht übernehmen "
                         "(nicht im Haus oder kein SNOW-Dienst-Mitarbeiter)")
    hat = json.loads(zeile[von]["zeiten"] or "null") or [list(TAG)]
    schon = json.loads(zeile[an]["zeiten"] or "[]") if an in zeile else []
    a, b = zeit or TAG
    nimmt = [[max(x, a), min(y, b)] for x, y in hat if max(x, a) < min(y, b)]
    bleibt = [[x, y] for p, q in hat for x, y in ((p, min(q, a)), (max(p, b), q)) if x < y]
    if not nimmt:
        raise ValueError(f"{voll(ma[von])} hat am {tag:%d.%m.%Y} in dieser Zeit keinen SNOW-Dienst")
    if not bleibt:  # der ganze Dienst
        db.execute("DELETE FROM ticket WHERE datum=? AND ma_id=?", (d, von))
        neu = min(ma[an]["stunden"], h.get(an, 0) + h[von])
        zeiten = vereinen(schon + hat) if zeile[von]["zeiten"] else schon
    else:
        teil = sum(y - x for x, y in nimmt) / 60
        neu = h.get(an, 0) + teil
        if teil >= h[von]:
            raise ValueError(f"Für {voll(ma[von])} bliebe dann nichts mehr übrig. Bitte den ganzen Dienst abgeben.")
        if neu > ma[an]["stunden"]:
            raise ValueError(f"{voll(ma[an])} arbeitet {std(ma[an]['stunden'])} h am Tag und hätte dann {std(neu)} h SNOW-Dienst")
        # Uhrzeiten für den Rest nur, wenn sie bekannt sind: wer sich den Tag schon ohne Uhrzeit teilt, behält nur Stunden
        rest = json.dumps(bleibt) if zeile[von]["zeiten"] or h[von] >= TICKET_STUNDEN else None
        db.execute("UPDATE ticket SET stunden=?, zeiten=? WHERE datum=? AND ma_id=?", (h[von] - teil, rest, d, von))
        zeiten = vereinen(schon + nimmt)
    db.execute("INSERT OR REPLACE INTO ticket VALUES (?,?,?,?)",
               (d, an, neu, json.dumps(zeiten) if zeiten and zeiten != [list(TAG)] else None))
    return nimmt if bleibt else None


def tauschen(db: sqlite3.Connection, e: dict, heute: date | None = None) -> None:
    """Abgesprochener Tausch: `ersatz` übernimmt den Dienst von `ma_id` am `datum`, mit `von` und `bis` („12:15“)
    nur diese Zeit davon. Mit `gegen` (Datum) übernimmt `ma_id` dafür den Dienst des Kollegen an jenem Tag."""
    grund = str(e.get("grund") or "").strip()[:200]
    if not grund or not e.get("ersatz"):
        raise ValueError("Bitte Grund und Kollegen angeben")
    von, an, tag = int(e["ma_id"]), int(e["ersatz"]), date.fromisoformat(str(e["datum"]))
    ma = {m["id"]: m for m in db.execute("SELECT * FROM mitarbeiter")}
    if von not in ma:
        raise ValueError("Mitarbeiter unbekannt")
    gegen = date.fromisoformat(str(e["gegen"])) if e.get("gegen") else None
    vorher = merke(db, [t.isoformat() for t in (tag, gegen) if t])
    nimmt = uebergeben(db, ma, tag, von, an, fenster(e.get("von"), e.get("bis")) if e.get("von") or e.get("bis") else None)
    if nimmt:
        if gegen:
            raise ValueError("Ein Gegendienst geht nur, wenn der ganze Dienst abgegeben wird")
        text = f"{grund} ({uhr(nimmt)} übernimmt: {voll(ma[an])})"
    else:
        text = f"{grund} (übernimmt: {voll(ma[an])})"
    if gegen:
        uebergeben(db, ma, gegen, an, von)
        text = f"{grund} (getauscht mit {voll(ma[an])}, dafür dessen Dienst am {gegen:%d.%m.%Y})"
    db.execute("INSERT INTO verschiebung (datum, ma_id, grund, vorher) VALUES (?,?,?,?)",
               (tag.isoformat(), von, text, vorher))
    planen(db, heute)


def eintragen(db: sqlite3.Connection, e: dict, heute: date | None = None) -> list[str] | None:
    """Setzt einen Status für Mitarbeiter x Tage. Gibt die Tage zurück, an denen dadurch ein
    zugeteilter SNOW-Dienst platzt und noch kein Grund angegeben wurde (dann wird nichts gespeichert).
    Mit `ersatz` übernimmt dieser Kollege die geplatzten Dienste, sonst vergibt planen() sie neu."""
    heute = heute or date.today()
    status, grund = e.get("status") or "", str(e.get("grund") or "").strip()[:200]
    ids, tage = [int(i) for i in e["ma_ids"]], [date.fromisoformat(str(t)) for t in e["daten"]]
    ma = {m["id"]: m for m in db.execute("SELECT * FROM mitarbeiter")}
    if (status and status not in STATUS) or not ids or not tage or len(ids) * len(tage) > 20000 or set(ids) - set(ma):
        raise ValueError("Auswahl oder Status ungültig")
    dienste = {(r[0], r[1]) for r in db.execute("SELECT datum, ma_id FROM ticket WHERE datum>=?", (heute.isoformat(),))}
    geplatzt = [(d.isoformat(), i) for i in ids for d in tage
                if (d.isoformat(), i) in dienste and not verfuegbar(ma[i], d, status)]
    if geplatzt and not grund:
        return sorted({d for d, _ in geplatzt})
    vorher = {d: merke(db, [d]) for d, _ in geplatzt}
    zellen = [(i, d.isoformat()) for i in ids for d in tage]
    if status:
        db.executemany("INSERT OR REPLACE INTO eintrag VALUES (?,?,?)", [(i, d, status) for i, d in zellen])
    else:
        db.executemany("DELETE FROM eintrag WHERE ma_id=? AND datum=?", zellen)
    if geplatzt and e.get("ersatz"):
        an = int(e["ersatz"])
        for d, i in geplatzt:
            uebergeben(db, ma, date.fromisoformat(d), i, an)
        grund += f" (übernimmt: {voll(ma[an])})"
    db.executemany("DELETE FROM ticket WHERE datum=? AND ma_id=?", geplatzt)  # auch jenseits des Vorlaufs (Wunschtage)
    db.executemany("INSERT INTO verschiebung (datum, ma_id, grund, vorher) VALUES (?,?,?,?)",
                   [(d, i, grund, vorher[d]) for d, i in geplatzt])
    planen(db, heute)  # Respin: der geplatzte Tag wird neu besetzt
    return None


def offen(db: sqlite3.Connection, heute: date) -> list[tuple]:
    """Was den Kollegen mit hinterlegter E-Mail-Adresse noch nicht gemeldet ist, ab heute:
    (Mitarbeiter, Datum, Stunden oder None für eine Absage, Uhrzeiten, Folgenummer des Kalendereintrags).
    Neue Termine gibt es nur für die festen 4 Wochen; was später liegt, kann sich noch verschieben."""
    ab, fest_bis = heute.isoformat(), (heute + timedelta(FEST_TAGE)).isoformat()
    ma = {m["id"]: m for m in db.execute("SELECT * FROM mitarbeiter WHERE email<>''")}
    soll = {(t["ma_id"], t["datum"]): (t["stunden"], t["zeiten"])
            for t in db.execute("SELECT * FROM ticket WHERE datum>=?", (ab,))}
    ist = {(g["ma_id"], g["datum"]): g for g in db.execute("SELECT * FROM gemeldet WHERE datum>=?", (ab,))}
    weg = [(ma[i], d, None, None, g["seq"] + 1) for (i, d), g in ist.items()
           if i in ma and g["stunden"] and (i, d) not in soll]
    neu = [(ma[i], d, h, z, ist[i, d]["seq"] + 1 if (i, d) in ist else 0) for (i, d), (h, z) in sorted(soll.items())
           if i in ma and d < fest_bis and ((i, d) not in ist or (ist[i, d]["stunden"], ist[i, d]["zeiten"]) != (h, z))]
    return weg + neu


def quittieren(db: sqlite3.Connection, m: sqlite3.Row, d: str, h: float | None, zeiten: str | None, seq: int) -> None:
    db.execute("INSERT OR REPLACE INTO gemeldet (ma_id, datum, stunden, seq, zeiten) VALUES (?,?,?,?,?)",
               (m["id"], d, h or 0, seq, zeiten))
    db.commit()


def termin(m: sqlite3.Row, d: str, h: float | None, zeiten: str | None, seq: int) -> EmailMessage:
    """E-Mail mit Kalendereintrag für einen SNOW-Dienst. Ohne Stunden sagt sie den Termin wieder ab.
    Mehrere Zeitspannen an einem Tag ergeben einen Termin vom ersten Anfang bis zum letzten Ende, die Spannen stehen im Titel."""
    tag = date.fromisoformat(d)

    def utc(minuten: int) -> str:
        # shortcut: rechnet mit der Zeitzone des Servers, der muss also auf deutsche Zeit gestellt sein
        return (datetime(tag.year, tag.month, tag.day, minuten // 60, minuten % 60)
                .astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))

    spannen = json.loads(zeiten or "null")
    teil = bool(h) and h < TICKET_STUNDEN
    wer, wann = f"{m['vorname']} {m['name']}".strip(), f"{WOCHENTAGE[tag.weekday()]}, {tag:%d.%m.%Y}"
    # Zeilen über 75 Zeichen muss ein Kalender nicht annehmen, lange E-Mail-Adressen werden deshalb umbrochen
    ics = "\r\n".join("\r\n ".join(z[i:i + 70] for i in range(0, len(z), 70) or [0]) for z in (
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Anwesenheitsliste//SNOW-Dienst//DE",
        f"METHOD:{'REQUEST' if h else 'CANCEL'}", "BEGIN:VEVENT",
        f"UID:snow-{d}-{m['id']}@anwesenheitsliste", f"SEQUENCE:{seq}",
        f"DTSTAMP:{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{utc((spannen or [TAG])[0][0])}", f"DTEND:{utc((spannen or [TAG])[-1][1])}",
        "SUMMARY:SNOW-Dienst" + (f" {uhr(spannen)}" if spannen else f" ({std(h)} h)".replace(",", "\\,") if teil else ""),
        f"ORGANIZER;CN=Anwesenheitsliste:mailto:{ABSENDER}", f"ATTENDEE;RSVP=FALSE:mailto:{m['email']}",
        f"STATUS:{'CONFIRMED' if h else 'CANCELLED'}",
        "TRANSP:TRANSPARENT", "X-MICROSOFT-CDO-BUSYSTATUS:FREE",  # steht im Kalender, blockiert aber keine Besprechungen
        "END:VEVENT", "END:VCALENDAR", ""))
    if not h:
        betreff, text = "Entfällt: ", f"Der SNOW-Dienst von {wer} am {wann} entfällt. Der Termin wird aus dem Kalender entfernt."
    else:
        betreff = "Geändert: " if seq else ""
        text = (f"Für {wer} ist am {wann} SNOW-Dienst eingetragen, "
                + (f"{uhr(spannen)}." if spannen
                   else f"{std(h)} Stunden. Die Uhrzeit bitte mit den Kollegen absprechen." if teil else "8:00 bis 16:30 Uhr.")
                + "\nDer Termin in dieser E-Mail trägt sich in den Kalender ein. Ändert sich der Dienst, kommt eine neue E-Mail.")
    mail = EmailMessage()
    mail["Subject"], mail["From"], mail["To"] = f"{betreff}SNOW-Dienst am {wann}", ABSENDER, m["email"]
    mail.set_content(text + "\n\nDiese E-Mail kommt automatisch aus der Anwesenheitsliste mit SNOW-Diensten.\n")
    mail.add_alternative(ics, subtype="calendar", params={"method": "REQUEST" if h else "CANCEL"})
    return mail


def melden(db: sqlite3.Connection, heute: date | None = None) -> int:
    """Schickt für jeden neuen, geänderten oder entfallenen SNOW-Dienst ab heute eine E-Mail mit Kalendereintrag.
    Die Sperre gilt nur beim Lesen und Merken, nicht während des Versands."""
    if not (SMTP and ABSENDER):
        return 0
    with SPERRE:
        auftraege = offen(db, heute or date.today())
    if not auftraege:
        return 0
    host, _, port = SMTP.partition(":")
    gesendet = 0
    with smtplib.SMTP(host, int(port or 25), timeout=10) as server:
        if SMTP_USER:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
        for auftrag in auftraege:
            try:
                server.send_message(termin(*auftrag))
            except smtplib.SMTPRecipientsRefused as fehler:  # eine falsche Adresse hält die anderen nicht auf
                print(f"E-Mail an {auftrag[0]['email']} abgelehnt: {fehler}", flush=True)
                continue
            with SPERRE:
                quittieren(db, *auftrag)
            gesendet += 1
    return gesendet


def mailschleife() -> None:
    while True:
        time.sleep(MAIL_ABSTAND)
        try:
            melden(DB)
        except Exception as fehler:  # noqa: BLE001 - die Schleife soll jeden Fehler überleben und es später neu versuchen
            print(f"E-Mail-Versand fehlgeschlagen, nächster Versuch folgt: {fehler}", flush=True)


def zustand(db: sqlite3.Connection, von: date, bis: date) -> dict:
    planen(db)
    zeitraum = (von.isoformat(), bis.isoformat())
    heute = date.today()
    vorschau_bis = (heute + timedelta(days=13)).isoformat()  # heute und die 13 Tage danach, wie die 14-Tage-Ansicht
    dann = {k["id"]: k["stunden"] for k in stand(db, vorschau_bis)}
    return {
        "heute": heute.isoformat(),
        "vorschau_bis": vorschau_bis,
        "vorlauf": plan_tage(heute),
        "mail": bool(SMTP and ABSENDER),
        "mitarbeiter": [dict(m) for m in db.execute("SELECT * FROM mitarbeiter WHERE aktiv AND ticket ORDER BY id")],
        "eintraege": [list(r) for r in db.execute(
            "SELECT ma_id, datum, status FROM eintrag WHERE datum BETWEEN ? AND ?", zeitraum)],
        "tickets": [[*r[:3], json.loads(r[3] or "null")] for r in db.execute(
            "SELECT datum, ma_id, stunden, zeiten FROM ticket WHERE datum BETWEEN ? AND ?", zeitraum)],
        "feiertage": sorted(d.isoformat() for j in range(von.year, bis.year + 1)
                            for d in feiertage(j) if von <= d <= bis),
        "stichtag": einstellung(db, "stichtag"),
        # angezeigt wird nur Geleistetes, geplant wird mit allem; „in14“ zählt die schon eingeteilten Dienste dazu
        "konto": [{**k, "in14": dann[k["id"]]} for k in konto(db, heute.isoformat())],
        "verschiebungen": [dict(r) for r in db.execute(
            "SELECT v.id, v.datum, v.grund, m.name, m.vorname FROM verschiebung v "
            "JOIN mitarbeiter m ON m.id = v.ma_id WHERE v.id > ? ORDER BY v.id DESC LIMIT 20",
            (int(einstellung(db, "versch_ab") or 0),))],
    }


def aendern(db: sqlite3.Connection, pfad: str, e: object) -> tuple[int, dict]:
    """Führt eine Änderung aus und gibt Statuscode und Antwort zurück.
    Gemeinsamer Weg für den Server und für die Demo im Browser (demo.py)."""
    try:
        if not isinstance(e, dict):
            raise ValueError("Eingabe ungültig")
        with SPERRE:
            try:
                if pfad == "/api/eintrag":
                    tage = eintragen(db, e)
                    if tage:
                        return 409, {"grund_noetig": tage}
                elif pfad == "/api/tausch":
                    tauschen(db, e)
                elif pfad == "/api/wunsch":
                    wuenschen(db, e)
                elif pfad == "/api/rueckgaengig":
                    zuruecknehmen(db, e)
                elif pfad == "/api/reset":
                    zuruecksetzen(db, e)
                    planen(db)
                elif pfad == "/api/mitarbeiter":
                    speichere_ma(db, e)
                    planen(db)
                else:
                    return 404, {"fehler": "nicht gefunden"}
            except Exception:
                db.rollback()
                raise
    except (ValueError, KeyError, TypeError) as f:
        return 400, {"fehler": str(f) or "Eingabe ungültig"}
    return 200, {"ok": True}


class Handler(BaseHTTPRequestHandler):
    def antwort(self, code: int, daten: dict | bytes, typ: str = "application/json") -> None:
        body = daten if isinstance(daten, bytes) else json.dumps(daten).encode()
        self.send_response(code)
        self.send_header("Content-Type", typ + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/":
            return self.antwort(200, (ORDNER / "index.html").read_bytes(), "text/html")
        if url.path == "/schrift.woff2":  # CI-Schrift lokal, das Firmennetz soll keine fremden Server abrufen
            return self.antwort(200, (ORDNER / "schrift.woff2").read_bytes(), "font/woff2")
        if url.path == "/logo.png":  # Signet der FI-SP, aus demselben Grund lokal
            return self.antwort(200, (ORDNER / "logo.png").read_bytes(), "image/png")
        if url.path != "/api/zustand":
            return self.antwort(404, {"fehler": "nicht gefunden"})
        try:
            q = parse_qs(url.query)
            von, bis = date.fromisoformat(q["von"][0]), date.fromisoformat(q["bis"][0])
            if not 0 <= (bis - von).days <= 400:
                raise ValueError
        except (KeyError, ValueError):
            return self.antwort(400, {"fehler": "Zeitraum ungültig"})
        with SPERRE:
            self.antwort(200, zustand(DB, von, bis))

    def do_POST(self) -> None:
        try:
            # JSON-Pflicht: fremde Webseiten können so keine Einträge unterschieben (CSRF)
            if self.headers.get("Content-Type") != "application/json":
                raise ValueError("nur JSON")
            laenge = int(self.headers.get("Content-Length", 0))
            if not 0 < laenge <= 1_000_000:
                raise ValueError("Anfrage zu groß oder leer")
            e = json.loads(self.rfile.read(laenge))
        except ValueError as f:
            return self.antwort(400, {"fehler": str(f) or "Eingabe ungültig"})
        self.antwort(*aendern(DB, self.path, e))


def selbsttest() -> None:
    db = oeffne(":memory:")
    mo = date(2027, 1, 4)  # Montag, in den 4 Wochen danach liegt kein Feiertag
    fest_bis = (mo + timedelta(FEST_TAGE)).isoformat()
    for name, h, frei in (("A", 8, ""), ("B", 8, ""), ("C", 6, ""), ("D", 8, "4")):
        speichere_ma(db, {"name": name, "stunden": h, "ticket": True, "frei_tage": frei})
    speichere_ma(db, {"name": "KeinTicket"})
    planen(db, mo)
    tage = db.execute("SELECT datum, SUM(stunden) s FROM ticket GROUP BY datum").fetchall()
    soll = [(mo + timedelta(n)).isoformat() for n in range(plan_tage(mo)) if arbeitstag(mo + timedelta(n))]
    assert [t["datum"] for t in tage] == soll and soll[-1] == "2028-12-29" and all(t["s"] == 8 for t in tage), \
        "jeder Arbeitstag bis zum Ende des nächsten Jahres braucht genau 8 h"
    assert max(abs(k["saldo"]) for k in konto(db)) <= 8, "niemand weicht mehr als einen Dienst vom fairen Anteil ab"
    assert not db.execute("SELECT 1 FROM ticket WHERE ma_id=4 AND strftime('%w', datum)='5'").fetchone(), \
        "fester freier Freitag bleibt frei"
    assert not db.execute("SELECT 1 FROM ticket WHERE ma_id=5").fetchone(), "nur Ticket-Mitarbeiter"

    t = db.execute("SELECT * FROM ticket ORDER BY datum, stunden DESC").fetchone()
    krank = {"ma_ids": [t["ma_id"]], "daten": [t["datum"]], "status": "krank"}
    vorher = {k["id"]: k["saldo"] for k in konto(db)}
    assert eintragen(db, krank, mo) == [t["datum"]], "Dienst verschieben geht nur mit Grund"
    assert eintragen(db, {**krank, "grund": "Arzt"}, mo) is None
    neu = db.execute("SELECT ma_id, stunden FROM ticket WHERE datum=?", (t["datum"],)).fetchall()
    assert t["ma_id"] not in [n["ma_id"] for n in neu] and sum(n["stunden"] for n in neu) == 8, "Respin besetzt neu"
    nachher = {k["id"]: k["saldo"] for k in konto(db)}
    assert nachher[t["ma_id"]] < vorher[t["ma_id"]], "wer verschiebt, muss nachholen"
    assert nachher[neu[0]["ma_id"]] > vorher[neu[0]["ma_id"]], "wer einspringt, bekommt es gutgeschrieben"

    # Tausch unter Kollegen: A (id 1) und B (id 2) drehen je einen vollen Dienst
    x, y = (db.execute("SELECT datum FROM ticket WHERE ma_id=? AND stunden=8 AND datum>? ORDER BY datum",
                       (i, mo.isoformat())).fetchone()[0] for i in (1, 2))
    wer = lambda tag: {r[0] for r in db.execute("SELECT ma_id FROM ticket WHERE datum=?", (tag,))}  # noqa: E731
    vorher = {k["id"]: k["h"] for k in konto(db)}
    try:
        tauschen(db, {"ma_id": 1, "datum": x, "ersatz": 2}, mo)
        raise AssertionError("Tausch geht nur mit Grund")
    except ValueError:
        pass
    tauschen(db, {"ma_id": 1, "datum": x, "ersatz": 2, "gegen": y, "grund": "privat"}, mo)
    assert wer(x) == {2} and wer(y) == {1}, "Tausch dreht beide Dienste"
    assert {k["id"]: k["h"] for k in konto(db)} == vorher, "ein Tausch ändert die Konten nicht"
    assert eintragen(db, {"ma_ids": [1], "daten": [y], "status": "urlaub", "grund": "Urlaub", "ersatz": 2}, mo) is None
    assert wer(y) == {2}, "der abgesprochene Kollege übernimmt statt der Automatik"
    try:
        tauschen(db, {"ma_id": 2, "datum": y, "ersatz": 1, "grund": "zurück"}, mo)
        raise AssertionError("wer Urlaub hat, kann keinen Dienst übernehmen")
    except ValueError:
        db.rollback()

    # Wunschtag: C (6 h) wünscht sich einen Tag von A, der Rest wird aufgefüllt; Zurücknehmen stellt den Plan wieder her
    alles = lambda: [tuple(r) for r in db.execute("SELECT * FROM ticket ORDER BY datum, ma_id")]  # noqa: E731
    z = db.execute("SELECT datum FROM ticket WHERE ma_id=1 AND stunden=8 AND datum<? ORDER BY datum DESC", (fest_bis,)).fetchone()[0]
    plan, meldungen = alles(), db.execute("SELECT COUNT(*) FROM verschiebung").fetchone()[0]
    wuenschen(db, {"ma_id": 3, "datum": z}, mo)
    dienst = dict(db.execute("SELECT ma_id, stunden FROM ticket WHERE datum=?", (z,)).fetchall())
    assert dienst[3] == 6 and sum(dienst.values()) == 8, "Wunschtag: 6 h selbst, die übrigen 2 h füllt die Regel (hier mit A, der gerade frei wurde)"
    zuruecknehmen(db, {"id": db.execute("SELECT MAX(id) FROM verschiebung").fetchone()[0]}, mo)
    assert alles() == plan and db.execute("SELECT COUNT(*) FROM verschiebung").fetchone()[0] == meldungen, \
        "Zurücknehmen stellt den Plan wieder her und löscht die Meldung"
    # Abgabe nach Uhrzeit: B übernimmt 12:15 bis 15:30 Uhr von A. Es scheitern: außerhalb des Dienstes, keine Viertelstunde,
    # Ende vor Anfang, fast alles (dann den ganzen Dienst), mehr als die Tagesstunden von C, Gegendienst bei einer Teilzeit
    for falsch in ({"ersatz": 2, "von": "07:00", "bis": "09:00"}, {"ersatz": 2, "von": "12:10", "bis": "13:00"},
                   {"ersatz": 2, "von": "13:00", "bis": "12:00"}, {"ersatz": 2, "von": "08:00", "bis": "16:15"},
                   {"ersatz": 2, "von": "12:15"}, {"ersatz": 3, "von": "08:00", "bis": "15:00"},
                   {"ersatz": 2, "von": "12:15", "bis": "15:30", "gegen": y}):
        try:
            tauschen(db, {"ma_id": 1, "datum": z, "grund": "Termin", **falsch}, mo)
            raise AssertionError(f"Teilabgabe muss scheitern: {falsch}")
        except ValueError:
            db.rollback()
    vorher = {k["id"]: k["h"] for k in konto(db)}
    tag_z = lambda: {r[1]: (r[2], r[3]) for r in alles() if r[0] == z}  # noqa: E731
    tauschen(db, {"ma_id": 1, "datum": z, "ersatz": 2, "von": "12:15", "bis": "15:30", "grund": "Termin"}, mo)
    assert tag_z() == {1: (4.75, "[[480, 735], [930, 990]]"), 2: (3.25, "[[735, 930]]")}, \
        "B hat 12:15 bis 15:30 Uhr, A den Rest davor und danach (die halbe Stunde Pause bleibt bei A)"
    assert "12:15 bis 15:30 Uhr übernimmt: B" in db.execute("SELECT grund FROM verschiebung ORDER BY id DESC").fetchone()[0]
    nachher = {k["id"]: k["h"] for k in konto(db)}
    assert nachher[1] == vorher[1] - 3.25 and nachher[2] == vorher[2] + 3.25, "die abgegebene Zeit wandert im Konto mit"
    try:
        tauschen(db, {"ma_id": 1, "datum": z, "ersatz": 3, "von": "13:00", "bis": "15:00", "grund": "Termin"}, mo)
        raise AssertionError("A kann keine Zeit abgeben, die schon B hat")
    except ValueError:
        db.rollback()
    tauschen(db, {"ma_id": 1, "datum": z, "ersatz": 3, "von": "08:00", "bis": "09:00", "grund": "Termin"}, mo)
    tauschen(db, {"ma_id": 1, "datum": z, "ersatz": 2, "grund": "Termin"}, mo)  # den Rest ganz an B
    assert tag_z() == {2: (7, "[[540, 990]]"), 3: (1, "[[480, 540]]")}, "B hat jetzt alles ab 9:00 Uhr am Stück, C die erste Stunde"
    for _ in range(3):
        zuruecknehmen(db, {"id": db.execute("SELECT MAX(id) FROM verschiebung").fetchone()[0]}, mo)
    assert alles() == plan, "Zurücknehmen macht auch die Abgabe nach Uhrzeit rückgängig"

    # E-Mail-Meldungen: nur an hinterlegte Adressen; nach dem Quittieren ist nichts offen; Änderungen werden nachgemeldet
    for falsch in ({"email": "a@firma"}, {"email": "a@firma.example\nBcc: x@y.zz"}, {"handy": "0170 abc"}):
        try:
            speichere_ma(db, {"id": 1, "name": "A", "ticket": True, **falsch})
            raise AssertionError(f"ungültige Kontaktangabe angenommen: {falsch}")
        except ValueError:
            db.rollback()
    assert offen(db, mo) == [], "ohne E-Mail-Adresse wird nichts gemeldet"
    speichere_ma(db, {"id": 1, "name": "A", "ticket": True, "email": "a@firma.example", "handy": "+49 170 1234567"})
    auftraege = offen(db, mo)
    assert auftraege and all(a[0]["id"] == 1 and a[2] and a[4] == 0 for a in auftraege), "nur A hat eine Adresse"
    assert max(a[1] for a in auftraege) < fest_bis, "Kalendereinträge gibt es nur für die festen 4 Wochen"
    assert "METHOD:REQUEST" in termin(*auftraege[0]).get_body(("calendar",)).get_content()
    for a in auftraege:
        quittieren(db, *a)
    assert offen(db, mo) == [], "gemeldete Dienste werden nicht noch einmal verschickt"
    tauschen(db, {"ma_id": 1, "datum": z, "ersatz": 2, "von": "12:00", "bis": "15:00", "grund": "Termin"}, mo)
    (m, d, h, zt, seq), = offen(db, mo)
    assert (d, h, seq) == (z, 5, 1) and "SNOW-Dienst 8:00 bis 12:00 Uhr und 15:00 bis 16:30 Uhr" in \
        termin(m, d, h, zt, seq).get_body(("calendar",)).get_content(), "die Abgabe nach Uhrzeit ändert den Kalendereintrag"
    quittieren(db, m, d, h, zt, seq)
    tauschen(db, {"ma_id": 1, "datum": z, "ersatz": 2, "grund": "Termin"}, mo)
    (m, d, h, zt, seq), = offen(db, mo)
    assert (d, h, seq) == (z, None, 2) and "METHOD:CANCEL" in termin(m, d, h, zt, seq).get_body(("calendar",)).get_content(), \
        "ein abgegebener Dienst wird im Kalender abgesagt"
    for _ in range(2):
        zuruecknehmen(db, {"id": db.execute("SELECT MAX(id) FROM verschiebung").fetchone()[0]}, mo)
    (m, d, h, zt, seq), = offen(db, mo)  # die Absage ging nie raus, im Kalender stehen noch 5 h
    assert alles() == plan and (d, h, zt, seq) == (z, 8, None, 2), "nach dem Zurücknehmen wird nur der alte Stand nachgemeldet"
    quittieren(db, m, d, h, zt, seq)
    lang = termin({**m, "email": "maximiliane.beispiel-mustermann@abteilung-musterfirma.example"}, d, h, zt, seq)
    assert max(map(len, lang.get_body(("calendar",)).get_content().splitlines())) <= 75, "lange Zeilen im Kalender umbrechen"
    assert offen(db, mo) == [], "danach stimmt der Kalender wieder"
    speichere_ma(db, {"id": 1, "name": "A", "ticket": True, "email": "neu@firma.example"})
    assert offen(db, mo) and all(a[4] == 0 for a in offen(db, mo)), "eine neue Adresse bekommt alle Termine noch einmal"

    # Abwesenheit zurücknehmen: der Dienst geht erst zurück, wenn der Eintrag im Plan entfernt ist
    try:
        zuruecknehmen(db, {"id": 1}, mo)
        raise AssertionError("wer krank eingetragen ist, bekommt den Dienst nicht zurück")
    except ValueError:
        db.rollback()
    assert eintragen(db, {"ma_ids": [t["ma_id"]], "daten": [t["datum"]], "status": ""}, mo) is None
    zuruecknehmen(db, {"id": 1}, mo)
    assert t["ma_id"] in wer(t["datum"]), "nach dem Zurücknehmen hat der Erste seinen Dienst wieder"

    # Neuer Kollege: die festen 4 Wochen und Abgesprochenes bleiben, danach wird neu verteilt und er ist gleich dabei
    spaet = db.execute("SELECT datum FROM ticket WHERE ma_id=1 AND stunden=8 AND datum>'2028' ORDER BY datum").fetchone()[0]
    wuenschen(db, {"ma_id": 2, "datum": spaet}, date(2028, 1, 3))
    fest = [r for r in alles() if r[0] < fest_bis]
    speichere_ma(db, {"name": "E", "ticket": True}, mo)
    planen(db, mo)
    eigene = [r[0] for r in alles() if r[1] == 6]
    assert [r for r in alles() if r[0] < fest_bis] == fest and wer(spaet) == {2}, "Festes und Abgesprochenes bleibt"
    assert eigene and eigene[0] < "2027-03" and len(eigene) >= len(soll) // 5 - 5, "der Neue macht ab der 5. Woche voll mit"
    assert sorted({r[0] for r in alles()} | {t["datum"]}) == soll and max(abs(k["saldo"]) for k in konto(db)) <= 8, \
        "auch danach ist jeder Tag besetzt und es bleibt fair"

    # Zurücksetzen: Konto und Verschiebungsliste auf null, die Dienste selbst bleiben
    zuruecksetzen(db, {"ab": "2027-01-18"}, mo)
    assert all(k["h"] == 0 for k in konto(db, "2027-01-17")), "vor dem Stichtag zählt nichts mehr"
    assert sum(k["h"] for k in konto(db, "2027-01-18")) == 8, "ab dem Stichtag wird wieder gezählt"
    assert [r for r in alles() if r[0] < fest_bis] == fest and wer(spaet) == {2}, "Zurücksetzen lässt Festes und Abgesprochenes stehen"
    planen(db, mo)
    assert sorted({r[0] for r in alles()} | {t["datum"]}) == soll and max(abs(k["saldo"]) for k in konto(db)) <= 8, \
        "auch nach dem Zurücksetzen ist jeder Tag besetzt und es bleibt fair"
    assert zustand(db, mo, mo)["verschiebungen"] == [], "die Verschiebungsliste ist leer"
    assert all(k["in14"] >= k["stunden"] for k in zustand(db, mo, mo)["konto"]), "die Vorschau liegt nie unter dem Geleisteten"
    assert [aendern(db, p, e)[0] for p, e in (("/api/x", {}), ("/api/tausch", []), ("/api/tausch", {}))] == [404, 400, 400], \
        "unbekannte Wege und ungültige Eingaben werden abgelehnt"

    assert date(2027, 3, 26) in feiertage(2027) and not arbeitstag(date(2027, 3, 29)), "Karfreitag/Ostermontag 2027"
    print("Selbsttest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selbsttest()
    else:
        DB = oeffne(ORDNER / "dienstplan.db")
        if SMTP and ABSENDER:
            threading.Thread(target=mailschleife, daemon=True).start()
        print(f"Anwesenheitsliste läuft: http://localhost:{PORT}  (Strg+C beendet)"
              + ("" if SMTP and ABSENDER else ", E-Mail-Versand aus"), flush=True)
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
