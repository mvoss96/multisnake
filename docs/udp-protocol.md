# multiSnake UDP-Protokoll, Version 2

Binärer Zugang für Clients, die kein WebSocket/TLS sprechen können (ESP32-Handhelds,
PC-Client der Engine mcuGame). Ein UDP-Spieler spielt in derselben Runde wie die
Browser-Spieler und ist für sie ein normaler Mitspieler.

Referenz-Implementierung: `backend/game/udp_protocol.py` (Kodierung beider Richtungen),
`backend/udp_server.py` (Sitzungen), Testclient `backend/scripts/udp_client.py`.

## Grundregeln

- Server-Port: `UDP_PORT`, Standard **47300/udp**.
- Alle Zahlen **Little Endian**. `u8/u16/u32` vorzeichenlos, `i8/i16` Zweierkomplement,
  `f32` IEEE 754.
- Jedes Datagramm ist **höchstens 1200 Byte** groß, in beide Richtungen.
- Jedes Datagramm beginnt mit demselben 4-Byte-Kopf. Datagramme mit falschem Magic,
  falscher Version, unbekanntem Typ oder falscher Länge verwirft der Server **ohne
  Antwort**. Ein Client sollte es genauso halten.
- Koordinaten sind ganzzahlige Welteinheiten. Das Feld geht von (0, 0) links oben bis
  (board_w, board_h); **y zeigt nach unten**.
  Bei 30 Hz und ~3 Einheiten Bewegung je Tick interpoliert der Client zwischen zwei
  Ticks, um ruckfrei zu zeichnen.
- Winkel im INPUT sind Radiant: 0 = +x (rechts), π/2 = +y (unten).
- Zeichenketten sind UTF-8 mit vorangestellter Länge in Byte, ohne Nullterminator.

### Kopf (alle Datagramme)

| Offset | Typ   | Feld    | Wert |
|-------:|-------|---------|------|
| 0      | u8[2] | magic   | `0x4D 0x53` (ASCII `MS`) |
| 2      | u8    | version | `2` |
| 3      | u8    | type    | siehe Tabelle |

| type   | Richtung         | Name      | Größe |
|--------|------------------|-----------|-------|
| `0x01` | Client → Server  | JOIN      | genau 64 |
| `0x02` | Client → Server  | INPUT     | genau 24 |
| `0x03` | Client → Server  | LEAVE     | genau 8 |
| `0x81` | Server → Client  | CHALLENGE | 20 |
| `0x82` | Server → Client  | WELCOME   | 21 + 6 × Hindernisse |
| `0x83` | Server → Client  | STATE     | variabel, ≤ 1200 |
| `0x84` | Server → Client  | REJECT    | 8 |

## Ablauf

```
Client                                   Server
  JOIN (token = 16 × 0x00)        ──►
                                  ◄──    CHALLENGE (token)
  JOIN (token aus CHALLENGE)      ──►
                                  ◄──    WELCOME (session)
  INPUT (seq 1, 2, 3, …)          ──►
                                  ◄──    STATE mit 30 Hz (1–4 Datagramme je Tick)
  …
  LEAVE                           ──►    (optional; sonst Timeout)
```

**Schutz gegen Reflexion:** Solange eine Adresse nicht bewiesen hat, dass sie
Antworten empfängt, ist jede Antwort kleiner als die Anfrage: CHALLENGE (20 Byte)
auf JOIN (64 Byte), REJECT (8 Byte) auf INPUT (24 Byte). Zustand bekommt nur, wer
den Token aus der CHALLENGE zurückgeschickt hat. Deshalb ist JOIN mit Füllbytes
auf 64 Byte festgelegt.

**Token:** 16 Byte, für den Client undurchsichtig. Er gilt nur für die Adresse
(IP und Port), an die er ging, und etwa 10 s lang. Ist er abgelaufen, antwortet der
Server mit einer neuen CHALLENGE; der Client schickt dann einfach diesen Token.

**Wiederholung:** Kommt auf ein JOIN binnen ~0,5 s keine Antwort, sendet der Client
es erneut. Ein JOIN von einer schon beigetretenen Adresse beantwortet der Server mit
derselben WELCOME (verlorene WELCOME); es entsteht kein zweiter Spieler.

**Identität:** Eine Sitzung ist an IP und Port des Clients gebunden. Wechselt der
Port (NAT, Neustart des Sockets), tritt der Client neu bei; die alte Sitzung läuft
nach dem Timeout ab.

**Lebenszeichen:** Der Client schickt **mindestens jede Sekunde** ein INPUT, auch
wenn sich nichts ändert (normal: ein INPUT je Frame). Nach `timeout_ms` (5000 ms)
ohne gültiges Datagramm entfernt der Server den Spieler. Danach beantwortet er
INPUTs mit REJECT `2`; der Client tritt neu bei.

**Grenzen:** Höchstens `MAX_UDP_PLAYERS` (32) UDP-Spieler gleichzeitig, sonst REJECT
`1`. Je Quell-IP höchstens `UDP_MAX_PACKETS_PER_SEC` (120) Datagramme pro Sekunde;
was darüber liegt, wird still verworfen.

## Client → Server

### JOIN (`0x01`, genau 64 Byte)

| Offset | Typ     | Feld     | Bedeutung |
|-------:|---------|----------|-----------|
| 0      | –       | Kopf     | type `0x01` |
| 4      | u16     | view_w   | Breite des Sichtfelds in Welteinheiten |
| 6      | u16     | view_h   | Höhe des Sichtfelds in Welteinheiten |
| 8      | u8[16]  | token    | beim ersten JOIN 16 × `0x00`, danach der Token aus CHALLENGE |
| 24     | u8      | name_len | 0…32 |
| 25     | u8[32]  | name     | UTF-8, mit `0x00` aufgefüllt |
| 57     | u8[7]   | –        | `0x00` |

Der Server begrenzt `view_w`/`view_h` auf 100…2000; WELCOME nennt die verwendeten
Werte. Ab dem ersten INPUT gilt die Sichtgröße aus dem INPUT. Der Name wird auf 20 Zeichen gekürzt, ein leerer Name wird zu `Spieler`, ein
schon vergebener bekommt einen Zusatz wie ` (2)`.

Das Sichtfeld sollte das Seitenverhältnis des Displays haben. Zum Vergleich: der
Browser zeigt in der Höhe 480 bis 1400 Welteinheiten (das Feld ist 1500 × 1500).

### INPUT (`0x02`, genau 24 Byte)

| Offset | Typ | Feld          | Bedeutung |
|-------:|-----|---------------|-----------|
| 0      | –   | Kopf          | type `0x02` |
| 4      | u32 | session       | aus WELCOME |
| 8      | u32 | seq           | Folgenummer, beginnt bei 1, je INPUT +1 |
| 12     | f32 | angle         | gewünschte Richtung in Radiant (nur gültig mit Flag-Bit 0) |
| 16     | u16 | view_w        | aktuelle Sichtbreite in Welteinheiten |
| 18     | u16 | view_h        | aktuelle Sichthöhe in Welteinheiten |
| 20     | u8  | flags         | Bit 0: `angle` ist gültig |
| 21     | u8  | dash          | Dash-Zähler |
| 22     | u8  | restart       | Neustart-Zähler |
| 23     | u8  | game_over_ack | zuletzt gesehener `death_count` |

Regeln, damit Verlust, Verdopplung und Vertauschung nichts kaputt machen:

- Der Server verarbeitet ein INPUT nur, wenn `seq` größer ist als das größte bisher
  verarbeitete `seq` dieser Sitzung. Ältere und doppelte zählen nur als Lebenszeichen.
- Alle Felder sind **Zustände, keine Ereignisse**. Jedes INPUT trägt die vollständige
  aktuelle Eingabe; ein verlorenes ersetzt das nächste.
- `angle`: die zuletzt gemeldete Richtung bleibt gültig, bis eine neue kommt. Ohne
  Bit 0 bleibt die Richtung unverändert. NaN und ±∞ werden ignoriert.
- `view_w`/`view_h`: Größe des Ausschnitts, den der Server ab dem nächsten Tick
  schickt, begrenzt auf 100…2000 wie im JOIN. So kann der Client mit wachsender
  Schlange herauszoomen (der Browser zeigt in der Höhe 480 bis 1400 Einheiten).
  Immer mitschicken; 0 bedeutet nicht „unverändert“, sondern wird auf 100 angehoben.
- `dash`: Der Client erhöht den Zähler (mod 256) bei jedem Druck auf Dash und schickt
  ihn in allen folgenden INPUTs mit. Jede Änderung löst genau einen Dash-Versuch aus
  (ohne volle Ladung passiert nichts, wie im Browser). Startwert 0.
- `restart`: ebenso ein Zähler, Startwert 0. Eine Änderung startet neu, **wenn der
  Spieler tot ist**; lebt er, wird sie nur vermerkt.
- `game_over_ack`: siehe Game-over unten. Startwert 0.

### LEAVE (`0x03`, genau 8 Byte)

| Offset | Typ | Feld    |
|-------:|-----|---------|
| 0      | –   | Kopf (type `0x03`) |
| 4      | u32 | session |

Entfernt den Spieler sofort. Keine Antwort. Geht es verloren, greift der Timeout.

## Server → Client

### CHALLENGE (`0x81`, 20 Byte)

| Offset | Typ    | Feld  |
|-------:|--------|-------|
| 0      | –      | Kopf (type `0x81`) |
| 4      | u8[16] | token |

### WELCOME (`0x82`)

| Offset | Typ | Feld           | Bedeutung |
|-------:|-----|----------------|-----------|
| 0      | –   | Kopf           | type `0x82` |
| 4      | u32 | session        | in jedes INPUT/LEAVE übernehmen |
| 8      | u16 | board_w        | Feldbreite (1500) |
| 10     | u16 | board_h        | Feldhöhe (1500) |
| 12     | u8  | tick_rate      | Ticks pro Sekunde (30) |
| 13     | u8  | –              | 0 |
| 14     | u16 | view_w         | verwendete Sichtbreite (aus dem JOIN) |
| 16     | u16 | view_h         | verwendete Sichthöhe (aus dem JOIN) |
| 18     | u16 | timeout_ms     | Timeout ohne Datagramm (5000) |
| 20     | u8  | obstacle_count | Anzahl Hindernisse |
| 21     | …   | obstacles      | je 6 Byte: `i16 x`, `i16 y`, `u16 radius` |

Hindernisse (runde Felsen, Kopf hinein = Tod) ändern sich während der Runde nicht und
kommen nur hier. Derzeit ist ihre Anzahl 0.

Am Rand liegt ein Stachelstreifen von 14 Einheiten Tiefe; berührt ihn der Kopf, stirbt
die Schlange. Das ist Spielregel, nicht Teil des Protokolls.

### REJECT (`0x84`, 8 Byte)

| Offset | Typ   | Feld   | Bedeutung |
|-------:|-------|--------|-----------|
| 0      | –     | Kopf   | type `0x84` |
| 4      | u8    | reason | `1` Server voll, `2` unbekannte Sitzung (neu beitreten) |
| 5      | u8[3] | –      | 0 |

### STATE (`0x83`)

Mit jedem Tick (30 Hz) bekommt jeder UDP-Spieler den Ausschnitt um seinen Kopf
(lebt er nicht, um die letzte Kameraposition). Er enthält alles, was im Rechteck
`cam ± view/2` liegt, plus 34 Einheiten Rand. Passt das nicht in 1200 Byte, verteilt
der Server es auf bis zu **4 Datagramme** mit gleicher `tick`-Nummer. Jedes Datagramm
ist für sich vollständig lesbar (kein Eintrag wird geteilt). Die Reihenfolge ist:
eigene Schlange, fremde Schlangen nach Abstand zum Sichtzentrum, dann Futter nach
Abstand. Was in 4 Datagramme nicht passt, entfällt (das Entfernteste zuerst).

Kopf jedes STATE-Datagramms:

| Offset | Typ | Feld       | Bedeutung |
|-------:|-----|------------|-----------|
| 0      | –   | Kopf       | type `0x83` |
| 4      | u32 | tick       | Tick-Nummer des Servers, steigt um 1 je Tick (bleibt stehen, solange das Spiel pausiert ist) |
| 8      | u8  | part       | 0 … part_count−1 |
| 9      | u8  | part_count | Datagramme dieses Ticks (1…4) |

Danach, **nur in part 0**: Eigener Block (20 Byte) und Rangliste. In allen Teilen
folgen dann Schlangen und Futter.

#### Eigener Block (nur part 0, 20 Byte ab Offset 10)

| Offset | Typ | Feld        | Bedeutung |
|-------:|-----|-------------|-----------|
| +0     | u8  | flags       | Bit 0 lebt, Bit 1 dasht, Bit 2 Game-over offen, Bit 3 unverwundbar (Debug), Bit 4 Spiel pausiert (Debug) |
| +1     | u8  | death_count | zählt Game-overs dieser Sitzung (mod 256) |
| +2     | u16 | own_id      | Id der eigenen Schlange in diesem Tick, 0 = keine |
| +4     | u32 | score       | Punktzahl; tot: Endstand der letzten Runde |
| +8     | u8  | dash_charge | Dash-Ladung, 255 = bereit |
| +9     | u8  | rank        | Platz unter allen lebenden Schlangen (1 = vorn), 0 = tot |
| +10    | u8  | alive_count | lebende Schlangen insgesamt (Bots und Menschen) |
| +11    | u8  | –           | 0 |
| +12    | i16 | cam_x       | Mittelpunkt des Ausschnitts |
| +14    | i16 | cam_y       | |
| +16    | u32 | last_seq    | größtes verarbeitetes `seq` |

#### Rangliste (nur part 0, direkt danach)

`u8 n` (höchstens 5), dann n Einträge, absteigend nach Punkten:

| Typ    | Feld     |
|--------|----------|
| u16    | id (wie bei den Schlangen) |
| u32    | score |
| u8[3]  | Farbe R, G, B |
| u8     | name_len (≤ 16) |
| u8[…]  | name (UTF-8, an Zeichengrenze auf 16 Byte gekürzt) |

#### Schlangen

`u8 n`, dann n Einträge:

| Typ   | Feld      | Bedeutung |
|-------|-----------|-----------|
| u16   | id        | stabil, solange die Schlange lebt; nach Respawn neue Id |
| u8[3] | color     | R, G, B |
| u8    | pattern   | 0 einfarbig, 1 Streifen, 2 Punkte |
| u8    | radius    | Körperradius in Einheiten (7…14) |
| u8    | flags     | Bit 0: erster Lauf beginnt mit dem Kopf, Bit 1 dasht, Bit 2 unverwundbar |
| u8    | direction | Blickrichtung, Winkel = direction × 2π / 256 |
| u8    | name_len  | ≤ 16 |
| u8[…] | name      | UTF-8 |
| u8    | run_count | Anzahl Läufe |
| …     | runs      | run_count Läufe |

Ein **Lauf** ist ein zusammenhängendes Stück des Körpers, vom Kopf zum Schwanz hin:

| Typ    | Feld   | Bedeutung |
|--------|--------|-----------|
| u8     | count  | Punkte im Lauf (≥ 1) |
| i16    | x0, y0 | erster Punkt, absolut |
| i8 × 2 | dx, dy | (count − 1)-mal: Abstand zum vorigen Punkt |

Der Körper ist ausgedünnt auf etwa einen Punkt je 10 Einheiten (Kopf und
Schwanzende immer dabei); der Client zeichnet Linien bzw. Kreise mit `radius` zwischen
den Punkten. Ein Körper zerfällt in mehrere Läufe, wenn er den Ausschnitt verlässt
und wieder betritt. Beginnt kein Lauf mit dem Kopf (Flag-Bit 0 aus), liegt der Kopf
außerhalb.

#### Futter

`u8 n`, dann n Einträge zu je 6 Byte:

| Typ | Feld  | Bedeutung |
|-----|-------|-----------|
| i16 | x     | |
| i16 | y     | |
| u8  | value | Punktwert 1, 2 oder 5 (Radius im Browser 5, 7, 9) |
| u8  | life  | verbleibende Lebenszeit, 255 = frisch, 0 = verschwindet gleich |

### Zusammensetzen beim Client

- Datagramme mit kleinerer `tick` als dem neuesten gesehenen verwerfen.
- Kommt ein neuer `tick`, gilt dieser. Fehlt ein Teil, kann der Client die
  vorhandenen Teile trotzdem zeichnen; fehlt part 0, behält er den eigenen Block und
  die Rangliste des letzten Ticks.
- `last_seq` erlaubt dem Client, zu sehen, welche seiner Eingaben schon angekommen ist.

### Game-over

Stirbt die eigene Schlange, erhöht der Server `death_count`, setzt Flag-Bit 2 und
schickt in `score` den Endstand. Das bleibt so in jedem STATE, bis

- ein INPUT mit `game_over_ack == death_count` kommt (Client hat es angezeigt), oder
- der Client neu startet (`restart`-Zähler ändern).

Bis zum Neustart bleibt der Spieler ohne Schlange in der Runde und bekommt weiter den
Ausschnitt um die Stelle, an der er starb.

## Testclient

```bash
cd backend
uv run uvicorn main:app --reload --host 0.0.0.0 --port 8000   # startet auch UDP 47300
uv run python scripts/udp_client.py --host 127.0.0.1 --seconds 20 --dump
```

Optionen: `--port`, `--name`, `--view W H`, `--seconds`, `--dump` (jede sichtbare
Schlange einzeln).
