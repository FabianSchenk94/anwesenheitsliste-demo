# Anwesenheitsliste mit SNOW-Diensten

Eine kleine Web-App für eine Abteilung: Wer ist da, wer hat frei, und wer übernimmt an welchem Tag den SNOW-Dienst (ServiceNow, 8:00 bis 16:30 Uhr). Die Dienste werden nach einer festen Regel fair verteilt: Den nächsten Dienst bekommt, wer gemessen an der eigenen Arbeitszeit bisher am wenigsten gemacht hat. Eingeteilt ist immer bis zum Ende des nächsten Jahres. Die ganze Regel steht in [LOGIK.md](LOGIK.md).

## Demo

Die Demo auf GitHub Pages läuft komplett im Browser und zeigt erfundene Namen. Es wird nichts gespeichert und nichts verschickt; nach dem Neuladen der Seite ist der Ausgangsstand zurück. Der erste Start dauert ein paar Sekunden, weil der Browser Python nachlädt (Pyodide, rund 6 MB).

## Selbst betreiben

Gebraucht wird nur Python ab Version 3.10, sonst nichts.

```
python3 dienstplan.py
```

Danach ist die Liste unter `http://localhost:8792` erreichbar, für Kollegen im selben Netz unter `http://<Rechnername>:8792`. Die Daten liegen in der Datei `dienstplan.db` neben dem Programm.

`python3 dienstplan.py --selftest` prüft die Regeln, ohne Daten anzufassen.

## Dateien

| Datei | Zweck |
| --- | --- |
| `dienstplan.py` | Server, Datenbank und die Regeln der Zuteilung |
| `index.html` | die Oberfläche |
| `LOGIK.md` | die Regeln der Zuteilung in Worten |
| `demo.py` | Beispieldaten für die Demo im Browser |
| `schrift.woff2` | Schrift Plus Jakarta Sans (SIL Open Font License) |
