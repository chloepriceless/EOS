# Einrichtung und Betrieb

## EOS-Verbindung

Die Basisadresse enthält nur Schema, Host und Port, zum Beispiel
`http://homeassistant.local:8503`. Kein `/v1/config` anhängen.
Die Verbindung wird bei der Einrichtung mit `GET /v1/config` geprüft.
Ein Optimierungsplan darf beim Start noch fehlen; Live-Werte bleiben dann nutzbar.
Ressourcen heißen standardmäßig `battery1` und `ev1` und müssen unterschiedlich sein.

## Quellsensoren

PV und Netz sollten lokal und zeitnah aktualisiert werden. Bei einer Neuinstallation
sind keine Sensoren vorbelegt; die Entitäten unten sind Beispiele:

| Größe | Entität | Erwartung |
|---|---|---|
| PV | `sensor.pv_power` | W oder kW, positiv |
| Netz | `sensor.grid_power` | W oder kW, Bezug positiv, Einspeisung negativ |
| Haus gesamt | `sensor.house_power` | einschließlich Auto und Wärmepumpe |
| Wärmepumpe | `sensor.heat_pump_power` | W oder kW |
| Auto-SoC | `sensor.ev_soc` | Faktor 0–1; alternativ Prozent im Dialog wählen |

Preis: EUR/kWh oder ct/kWh. Die Anzeige erfolgt in ct/kWh.
Für den dargestellten Hausverbrauch werden Auto und Wärmepumpe vom Gesamtverbrauch
abgezogen. Fehlende Messwerte werden nicht als Null ausgegeben.

## Hardware

Die Fronius-Modbus- und NRGkick-Integrationen müssen bereits eingerichtet sein.
Die Energiezentrale nutzt deren native Dienste und prüft Gerätebestätigungen.
Die Defaults im jeweiligen Treiber lassen sich mit JSON-Objekten überschreiben,
zum Beispiel `{"mode":"select.mein_speicher_modus"}` oder
`{"current":"number.mein_ladestrom"}`. Zulässig sind ausschließlich die im Treiber
definierten Schlüssel und Entitätsdomänen. Kein frei ausführbarer Plugin-Code im UI.

Neue Treiber implementieren `BatteryDriver` oder `WallboxDriver` in
`custom_components/eos_energiezentrale/energy/control/drivers.py` und werden in der
entsprechenden Registry sowie der Typauswahl registriert. Fachliche Tests ergänzen.

## Regelung

Die Integration prüft alle fünf Sekunden, einschließlich jeder vollen Minute.
EOS-Pläne werden höchstens alle 15 Sekunden, Prognosen alle 60 Sekunden abgerufen.
Vor jedem Planabruf wird zusätzlich der EOS-Health-Status gelesen. Eine laufende
Berechnung beziehungsweise das Warten auf einen aktuellen Plan wird oben im Panel
mit Laufzeit angezeigt. Bei erreichbarem EOS erhalten temporäre Abrufprobleme
bis zu fünf Minuten ohne Fehlermeldung; erneute Versuche verlängern das Fenster
nicht. Ein nicht mehr frischer Status unterdrückt keine Warnung. Alte EOS-Versionen
ohne Phasenstatus werden anhand ihrer Start- und Abschlusszeitpunkte ausgewertet;
bei mehrdeutigen gerundeten Zeitpunkten wird nur das Warten auf den Plan angezeigt.
Plangültigkeit, Stopps und Gerätefehler gelten weiterhin unverändert.
Bereits gelesene zukünftige Anweisungen werden anhand ihrer Ausführungszeit aktiviert.
Das Strom-Regelintervall begrenzt die Schreibfrequenz; eine neue Netzmessung nach dem
letzten Schreibvorgang ist ebenfalls erforderlich.
Ein unveränderter PV-Wert von 0 bis einschließlich 2 W bleibt nachts bis zu
12 Stunden gültig, auch bei Sensoren mit kW-Einheit nach Umrechnung. Für
PV-Leistung über 2 W gilt weiterhin die kurze Aktualitätsprüfung von 45 Sekunden.
Bei zeitweilig fehlendem Wert wird die PV-Quellenwarnung fünf Minuten
zurückgestellt. Nach zuletzt 0–2 W gilt stattdessen die längere Frist bis
12 Stunden nach dem ursprünglichen Messzeitpunkt. Der letzte kleine Wert bleibt
mit Altersangabe sichtbar; fehlende aktuelle Werte bleiben dennoch für die
Regelung ungültig. Diese Frist wird auch bei wiederholt fehlenden Modbus-Werten
nicht verlängert. Gerätefehler und ungültige Einheiten werden dadurch nicht verdeckt.

Das PV-Regelbudget berücksichtigt Netzleistung und Speicherentladung. Während
laufender PV-Autoladung darf die optionale Speicherunterstützung die EOS-Sperre
aufheben, soweit Speichergrenzen und Messwerte das zulassen. Für Fronius gilt
standardmäßig 4760 W als Lade- und Entladebasis. Netzlimit: 17250 W.

Phasenwechsel benötigen stabilen Überschuss beziehungsweise Mangel über die
eingestellte Wartezeit (standardmäßig 60 s). Vor dem Umschalten werden frische
Nullleistungsmessungen nach Abschalten verlangt. Stromauflösung und maximaler
Strom werden aus der Wallbox-Entität berücksichtigt; 0,1 A sind bei passender
Geräte-Schrittweite möglich.

`NON_EXPORT` sperrt hier die Speicherentladung; es setzt keine anlagenweite
dynamische Null-Einspeisung um. Fehlender oder abgelaufener Plan gibt den Speicher
zurück. Fehler bei Gerätebefehlen deaktivieren die Regelung. Eine unbestätigte
Rückgabe bleibt als Störung sichtbar und kann mit Ausschalten erneut versucht werden.

## Speichergrenzen

Mindest- und Maximal-SoC werden unter Panel → Einstellungen → Hausspeicher oder
über die zugehörigen Zahlenentitäten eingestellt. Mindest-SoC muss kleiner als
Maximal-SoC sein; gültiger Gesamtbereich ist 0–100 %. Lokale Regelung und EOS
verwenden dieselben gewünschten Grenzen.

Beim Speichern beziehungsweise Ändern der Zahlenentitäten werden die Werte auch
im Lesemodus an `devices.batteries.<battery_resource>` in EOS übergeben und
zurückgelesen. Ein eigener Status im Panel und ein Binärsensor zeigen die
Bestätigung. Die Geräteansteuerung wird dadurch nicht aktiviert. Bestehende
EOS-Grenzen werden ohne diese ausdrückliche Übergabe nicht automatisch übernommen.

Gespeicherte Vorgaben werden nach Neustarts weiter synchronisiert. Bei Fehlern
erfolgt nach 30 Sekunden ein weiterer Versuch; bestätigte Werte werden alle
60 Sekunden überprüft und bei externen Abweichungen wiederhergestellt. Andere
Batterieparameter und Geräte bleiben erhalten. Die nächste EOS-Optimierung
erstellt den Plan unter Berücksichtigung der geänderten Konfiguration.

## Alltagsplanung

Unter **Auto → Ladeplanung** stehen PV-Überschussladen mit eigenem PV-Ziel,
Schnellladen mit Standard-/Schnellladeziel und automatische Phasenwahl. Schnellladen
wird nach Neustart nicht automatisch wieder eingeschaltet. Die Liste mit bis zu
32 Ladezielen je Fahrzeug enthält einmalige oder wiederkehrende Abfahrten,
jeweils mit eigenem Ziel-SoC und Aktivschalter. Beim Löschen wird eine Bestätigung
abgefragt; Änderungen gelten nach dem Speichern. Das Backend wählt das nächste
aktive Ziel, bei gleichzeitigem Termin den höheren Ziel-SoC, und synchronisiert
es mit EOS. Ein abgelaufener Einzeltermin wird nicht automatisch gelöscht.

Einmalige Termine verwenden im API einen ISO-Zeitstempel mit Zeitzone. Im Panel
interpretiert das Backend die lokale Datumsauswahl in der Anlagenzeitzone.
Wiederkehrende Termine verwenden ebenfalls diese Zeitzone und Wochentage,
optional ergänzt durch gesetzliche Feiertage. Auch reine Feiertagspläne sind
möglich. Unter **Einstellungen** werden Bundesland und örtliche Feiertagsregeln
für Deutschland festgelegt; die Berechnung erfolgt lokal über `holidays`.
Allgemeine Speichergrenzen und E-Auto-Regelparameter gelten für alle Fahrzeuge.
Bestehende Einzelpläne werden beim ersten Speichern in die neue Liste übernommen;
danach erfolgt die Bearbeitung im Fahrzeugpanel anstelle der bisherigen nativen
Zeitplan- und Abfahrtsentitäten.

## Verlauf und Speicherung

Lokale Mess- und Modusdaten werden minütlich für zwei Tage in SQLite gespeichert.
InfluxDB 1.x ergänzt die letzten 24 Stunden; diese Verbindung ist optional.
Konfiguriere einen reinen Lesebenutzer. Zugangsdaten bleiben in der HA-Konfiguration
und werden weder an den Browser geschickt noch in Diagnosen ausgegeben.
Aktiviere die normale Home-Assistant-InfluxDB-Integration für die gewünschten
nativen Energiezentrale-Entitäten, wenn sie langfristig aufgezeichnet werden sollen.

Eigene Daten liegen unter `.storage/eos_energiezentrale/<config-entry-id>/`.
Sie werden bei Updates nicht aus dem HACS-Codeverzeichnis überschrieben und sind
Teil einer vollständigen HA-Konfigurationssicherung. Beim Entfernen der Integration
bleiben sie zur Wiederherstellung erhalten.

## Sprache

`auto` übernimmt die Frontend-Sprache von Home Assistant; nicht unterstützte
Sprachen fallen auf Englisch zurück. Inbetriebnahme-Option: `auto`, `en`, `de`, `es`.
Panel-Sprachdateien liegen in `energy/i18n`, native Dialog- und Entitätstexte in
`translations`. Weitere Sprachen ergänzen beide Bereiche, die Sprachauswahl
(`LANGUAGES` in `const.py`), die Startmeldungen in `frontend/src/utils/startupMessages.ts`
und Tests. Deutsch, Englisch und Spanisch (`es`) werden vollständig gepflegt; die Tests
verlangen für alle drei dieselben Schlüssel. Englisch bleibt der Rückfall.


## Persistente Steuerfreigabe

Ein- und Ausschalten der Energiesteuerung speichert die Freigabe separat in
`control.json` im Datenverzeichnis der Integration. Ein normaler HA-Stopp oder
Integrations-Reload gibt Geräte zurück, behält aber die gewünschte Freigabe.
Beim nächsten Start wartet eine gespeicherte Freigabe auf gültige Messwerte und
einen aktuellen EOS-Speicherplan, bevor Gerätebefehle wieder ausgeführt werden.
Der Wartezustand wird im Panel angezeigt. Regelfehler setzen die Freigabe dauerhaft
auf aus; ein Fehler beim Speichern wird sichtbar gemeldet.

Nach dem ersten Update auf diese Funktion die Steuerung einmal aktivieren, damit
die Freigabe gespeichert wird. Für eine Erstinstallation ohne gespeicherte
Freigabe bleibt der Lesemodus der Standard. Schnellladung wird weiterhin nicht
automatisch nach einem Neustart aktiviert.
