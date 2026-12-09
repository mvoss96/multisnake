"""Binäres UDP-Protokoll für Mikrocontroller-Clients (Byte-Layout: docs/udp-protocol.md).

Enthält beide Richtungen: der Server nutzt die Decoder für JOIN/INPUT/LEAVE und die
Encoder für CHALLENGE/WELCOME/STATE/REJECT; Tests und der Testclient nutzen die
Gegenstücke. Alle Werte Little Endian, jedes Datagramm höchstens MAX_DATAGRAM Byte.
"""

import math
import struct
from dataclasses import dataclass, field

from .game_room import GameRoom
from .obstacle import Obstacle

MAGIC = b"MS"
VERSION = 2
MAX_DATAGRAM = 1200

# Client -> Server
JOIN = 0x01
INPUT = 0x02
LEAVE = 0x03
# Server -> Client
CHALLENGE = 0x81
WELCOME = 0x82
STATE = 0x83
REJECT = 0x84

REJECT_FULL = 1
REJECT_UNKNOWN_SESSION = 2

TOKEN_SIZE = 16
NAME_MAX_BYTES = 32  # Name im JOIN
LABEL_MAX_BYTES = 16  # Name in Rangliste und Schlangen-Eintrag

JOIN_SIZE = 64
INPUT_SIZE = 24
LEAVE_SIZE = 8
REJECT_SIZE = 8

INPUT_FLAG_ANGLE = 0x01

SELF_ALIVE = 0x01
SELF_DASHING = 0x02
SELF_GAME_OVER = 0x04
SELF_INVULNERABLE = 0x08
SELF_PAUSED = 0x10

SNAKE_HEAD = 0x01
SNAKE_DASHING = 0x02
SNAKE_INVULNERABLE = 0x04

PATTERNS = ["solid", "stripes", "dots"]

_HEADER = struct.Struct("<2sBB")
_JOIN = struct.Struct("<HH16sB32s7x")
_INPUT = struct.Struct("<IIfHHBBBB")
_SESSION = struct.Struct("<I")
_WELCOME = struct.Struct("<IHHBxHHHB")
_OBSTACLE = struct.Struct("<hhH")
_STATE_HEAD = struct.Struct("<IBB")
_SELF = struct.Struct("<BBHIBBBxhhI")
_LEADER = struct.Struct("<HI3s")
_SNAKE_HEAD = struct.Struct("<H3sBBBB")
_RUN_START = struct.Struct("<Bhh")
_DELTA = struct.Struct("<bb")
_FOOD = struct.Struct("<hhBB")

# STATE-Kopf (Header + Tick + Teil/Teile) und die beiden Zähler-Bytes jedes Teils.
_PART_BASE = _HEADER.size + _STATE_HEAD.size + 2


def header(msg_type: int) -> bytes:
    return _HEADER.pack(MAGIC, VERSION, msg_type)


def parse_header(data: bytes) -> int | None:
    """Typ eines Datagramms, oder None bei fremdem Magic/falscher Version."""
    if len(data) < _HEADER.size:
        return None
    magic, version, msg_type = _HEADER.unpack_from(data)
    if magic != MAGIC or version != VERSION:
        return None
    return int(msg_type)


def _clip_utf8(text: str, max_bytes: int) -> bytes:
    """UTF-8 von text, an einer Zeichengrenze auf max_bytes gekürzt."""
    raw = text.encode("utf-8")[:max_bytes]
    return raw.decode("utf-8", errors="ignore").encode("utf-8")


def _rgb(color: str) -> bytes:
    return bytes.fromhex(color.lstrip("#")[:6])


def _i16(v: float) -> int:
    return max(-32768, min(32767, round(v)))


def _u8_unit(v: float) -> int:
    """0..1 -> 0..255."""
    return max(0, min(255, round(v * 255)))


def _angle_u8(angle: float) -> int:
    return round(angle / (2 * math.pi) * 256) % 256


# --- Client -> Server ------------------------------------------------------


@dataclass
class JoinRequest:
    view_w: int
    view_h: int
    token: bytes
    name: str


@dataclass
class InputPacket:
    session: int
    seq: int
    angle: float | None
    view_w: int
    view_h: int
    dash_count: int
    restart_count: int
    game_over_ack: int


def encode_join(view_w: int, view_h: int, name: str, token: bytes = bytes(TOKEN_SIZE)) -> bytes:
    raw = _clip_utf8(name, NAME_MAX_BYTES)
    return header(JOIN) + _JOIN.pack(view_w, view_h, token, len(raw), raw)


def decode_join(data: bytes) -> JoinRequest | None:
    if len(data) != JOIN_SIZE:
        return None
    view_w, view_h, token, name_len, name_raw = _JOIN.unpack_from(data, _HEADER.size)
    if name_len > NAME_MAX_BYTES:
        return None
    name = name_raw[:name_len].decode("utf-8", errors="ignore")
    return JoinRequest(view_w, view_h, token, name)


def encode_input(
    session: int,
    seq: int,
    angle: float | None,
    view_w: int,
    view_h: int,
    dash_count: int = 0,
    restart_count: int = 0,
    game_over_ack: int = 0,
) -> bytes:
    flags = INPUT_FLAG_ANGLE if angle is not None else 0
    return header(INPUT) + _INPUT.pack(
        session, seq, angle or 0.0, view_w, view_h, flags, dash_count, restart_count, game_over_ack
    )


def decode_input(data: bytes) -> InputPacket | None:
    if len(data) != INPUT_SIZE:
        return None
    session, seq, angle, view_w, view_h, flags, dash, restart, ack = _INPUT.unpack_from(
        data, _HEADER.size
    )
    # NaN/Inf würden die Kopf-Koordinaten vergiften (siehe DirectionMessage).
    has_angle = bool(flags & INPUT_FLAG_ANGLE) and math.isfinite(angle)
    return InputPacket(
        session, seq, angle if has_angle else None, view_w, view_h, dash, restart, ack
    )


def encode_leave(session: int) -> bytes:
    return header(LEAVE) + _SESSION.pack(session)


def decode_leave(data: bytes) -> int | None:
    if len(data) != LEAVE_SIZE:
        return None
    (session,) = _SESSION.unpack_from(data, _HEADER.size)
    return int(session)


# --- Server -> Client ------------------------------------------------------


def encode_challenge(token: bytes) -> bytes:
    return header(CHALLENGE) + token


def decode_challenge(data: bytes) -> bytes | None:
    if len(data) != _HEADER.size + TOKEN_SIZE:
        return None
    return data[_HEADER.size :]


def encode_reject(reason: int) -> bytes:
    return header(REJECT) + bytes([reason, 0, 0, 0])


@dataclass
class Welcome:
    session: int
    board_w: int
    board_h: int
    tick_rate: int
    view_w: int
    view_h: int
    timeout_ms: int
    obstacles: list[tuple[int, int, int]]


def encode_welcome(
    session: int,
    board_w: float,
    board_h: float,
    tick_rate: int,
    view_w: int,
    view_h: int,
    timeout_ms: int,
    obstacles: list[Obstacle],
) -> bytes:
    out = bytearray(header(WELCOME))
    out += _WELCOME.pack(
        session,
        round(board_w),
        round(board_h),
        tick_rate,
        view_w,
        view_h,
        timeout_ms,
        len(obstacles),
    )
    for o in obstacles:
        out += _OBSTACLE.pack(_i16(o.position.x), _i16(o.position.y), round(o.radius))
    return bytes(out)


def decode_welcome(data: bytes) -> Welcome:
    off = _HEADER.size
    session, bw, bh, rate, vw, vh, timeout_ms, n = _WELCOME.unpack_from(data, off)
    off += _WELCOME.size
    obstacles = []
    for _ in range(n):
        obstacles.append(_OBSTACLE.unpack_from(data, off))
        off += _OBSTACLE.size
    return Welcome(session, bw, bh, rate, vw, vh, timeout_ms, obstacles)


# --- Zustand ---------------------------------------------------------------


class SnakeIds:
    """Kurze, stabile u16-Ids für Schlangen-UUIDs (gleich für alle Clients)."""

    def __init__(self) -> None:
        self._ids: dict[str, int] = {}
        self._next = 1

    def get(self, key: str) -> int:
        sid = self._ids.get(key)
        if sid is None:
            used = set(self._ids.values())
            while self._next in used:
                self._next = self._next % 0xFFFF + 1
            sid = self._next
            self._next = self._next % 0xFFFF + 1
            self._ids[key] = sid
        return sid

    def keep_only(self, keys: set[str]) -> None:
        self._ids = {k: v for k, v in self._ids.items() if k in keys}


@dataclass
class FrameSnake:
    key: str
    sid: int
    head: tuple[float, float]
    radius: float
    points: list[tuple[int, int]]  # ausgedünnt, ganzzahlig, Kopf zuerst
    bbox: tuple[int, int, int, int]
    fixed: bytes  # id, Farbe, Muster, Radius, Flags (ohne Kopf-Bit), Richtung, Name


@dataclass
class Frame:
    """Alles aus einem Tick, was für jeden UDP-Spieler gleich ist."""

    tick: int
    paused: bool
    snakes: dict[str, FrameSnake]
    foods: list[tuple[int, int, bytes]]
    leaderboard: bytes
    ranks: dict[str, int]
    alive_count: int


def _thin(points: list[tuple[float, float]], step: float) -> list[tuple[int, int]]:
    """Kopf, dann jeden Punkt mit mindestens step Abstand zum letzten behaltenen, dann Schwanz."""
    if not points:
        return []
    kept = [points[0]]
    lx, ly = points[0]
    for x, y in points[1:-1]:
        if math.hypot(x - lx, y - ly) >= step:
            kept.append((x, y))
            lx, ly = x, y
    if len(points) > 1:
        kept.append(points[-1])
    return [(_i16(x), _i16(y)) for x, y in kept]


def build_frame(room: GameRoom, ids: SnakeIds, body_step: float, leaderboard_size: int) -> Frame:
    snakes: dict[str, FrameSnake] = {}
    alive = []
    for player in room.players.all():
        snake = player.snake
        if snake is None:
            continue
        sid = ids.get(snake.id)
        pts = _thin([(p.x, p.y) for p in snake.points], body_step)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        flags = (SNAKE_DASHING if snake.dash_time_remaining > 0 else 0) | (
            SNAKE_INVULNERABLE if snake.invulnerable else 0
        )
        pattern = PATTERNS.index(snake.pattern) if snake.pattern in PATTERNS else 0
        name = _clip_utf8(player.name, LABEL_MAX_BYTES)
        fixed = (
            _SNAKE_HEAD.pack(
                sid,
                _rgb(snake.color),
                pattern,
                min(255, round(snake.radius)),
                flags,
                _angle_u8(snake.direction),
            )
            + bytes([len(name)])
            + name
        )
        head = snake.head()
        snakes[snake.id] = FrameSnake(
            snake.id,
            sid,
            (head.x, head.y),
            snake.radius,
            pts,
            (min(xs), min(ys), max(xs), max(ys)),
            fixed,
        )
        if snake.alive:
            alive.append(snake)
    ids.keep_only(set(snakes))

    alive.sort(key=lambda s: s.score, reverse=True)
    ranks = {s.id: i + 1 for i, s in enumerate(alive)}
    board = bytearray([min(leaderboard_size, len(alive))])
    for s in alive[:leaderboard_size]:
        name = _clip_utf8(s.name, LABEL_MAX_BYTES)
        board += _LEADER.pack(snakes[s.id].sid, s.score, _rgb(s.color)) + bytes([len(name)]) + name

    foods = [
        (
            round(f.position.x),
            round(f.position.y),
            _FOOD.pack(
                _i16(f.position.x),
                _i16(f.position.y),
                f.score_value,
                _u8_unit(f.remaining_life / f.max_life if f.max_life > 0 else 0.0),
            ),
        )
        for f in room.food_manager.foods.values()
    ]
    return Frame(
        room.tick_count, room.paused, snakes, foods, bytes(board), ranks, min(255, len(alive))
    )


@dataclass
class SelfInfo:
    flags: int
    death_count: int
    own_snake_id: int
    score: int
    dash_charge: float
    rank: int
    cam: tuple[int, int]
    last_seq: int


def _encode_runs(
    pts: list[tuple[int, int]], rect: tuple[float, float, float, float]
) -> tuple[bytes, bool]:
    """Punkte im Rechteck als Läufe; True, wenn der erste Lauf mit dem Kopf beginnt.

    Ein neuer Lauf beginnt nach Punkten außerhalb und bei Sprüngen über int8 hinaus.
    """
    x0, y0, x1, y1 = rect
    runs: list[list[tuple[int, int]]] = []
    current: list[tuple[int, int]] = []
    head_first = False
    for i, (x, y) in enumerate(pts):
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            if current:
                runs.append(current)
                current = []
            continue
        if current:
            px, py = current[-1]
            if not (-128 <= x - px <= 127 and -128 <= y - py <= 127) or len(current) == 255:
                runs.append(current)
                current = []
        if i == 0:
            head_first = True
        current.append((x, y))
    if current:
        runs.append(current)

    out = bytearray([min(255, len(runs))])
    for run in runs[:255]:
        out += _RUN_START.pack(len(run), run[0][0], run[0][1])
        for (px, py), (x, y) in zip(run, run[1:], strict=False):
            out += _DELTA.pack(x - px, y - py)
    return bytes(out), head_first


def encode_state(
    frame: Frame,
    own_key: str | None,
    self_info: SelfInfo,
    view: tuple[int, int],
    max_parts: int,
    margin: float,
) -> list[bytes]:
    """Zustand für einen Spieler: nur was im Sichtfeld um self_info.cam liegt,
    aufgeteilt auf höchstens max_parts Datagramme zu je MAX_DATAGRAM Byte."""
    cx, cy = self_info.cam
    hw, hh = view[0] / 2 + margin, view[1] / 2 + margin
    rect = (cx - hw, cy - hh, cx + hw, cy + hh)

    def dist2(p: tuple[float, float]) -> float:
        return (p[0] - cx) ** 2 + (p[1] - cy) ** 2

    # Eigene Schlange zuerst, dann nach Abstand des Kopfes zum Sichtzentrum.
    visible = [
        s
        for s in frame.snakes.values()
        if s.bbox[0] <= rect[2] and s.bbox[2] >= rect[0] and s.bbox[1] <= rect[3]
        if s.bbox[3] >= rect[1]
    ]
    visible.sort(key=lambda s: (s.key != own_key, dist2(s.head)))
    snake_chunks = []
    for s in visible:
        runs, head_first = _encode_runs(s.points, rect)
        if runs[0] == 0:
            continue
        fixed = bytearray(s.fixed)
        fixed[7] |= SNAKE_HEAD if head_first else 0  # Flags-Byte im _SNAKE_HEAD
        snake_chunks.append(bytes(fixed) + runs)

    food_chunks = [
        chunk
        for x, y, chunk in sorted(
            (f for f in frame.foods if rect[0] <= f[0] <= rect[2] and rect[1] <= f[1] <= rect[3]),
            key=lambda f: dist2((f[0], f[1])),
        )
    ]

    first_extra = (
        _SELF.pack(
            self_info.flags,
            self_info.death_count,
            self_info.own_snake_id,
            self_info.score,
            _u8_unit(self_info.dash_charge),
            min(255, self_info.rank),
            frame.alive_count,
            self_info.cam[0],
            self_info.cam[1],
            self_info.last_seq,
        )
        + frame.leaderboard
    )

    parts: list[tuple[list[bytes], list[bytes]]] = [([], [])]
    used = _PART_BASE + len(first_extra)

    def place(chunk: bytes, section: int) -> None:
        nonlocal used
        if _PART_BASE + len(chunk) > MAX_DATAGRAM:
            return
        if used + len(chunk) > MAX_DATAGRAM or len(parts[-1][section]) == 255:
            # Kein Platz mehr: neues Datagramm, oder Eintrag entfällt, wenn schon max_parts.
            if len(parts) >= max_parts:
                return
            parts.append(([], []))
            used = _PART_BASE
        parts[-1][section].append(chunk)
        used += len(chunk)

    for chunk in snake_chunks:
        place(chunk, 0)
    for chunk in food_chunks:
        place(chunk, 1)

    out = []
    for i, (snakes, foods) in enumerate(parts):
        buf = bytearray(header(STATE))
        buf += _STATE_HEAD.pack(frame.tick & 0xFFFFFFFF, i, len(parts))
        if i == 0:
            buf += first_extra
        buf.append(len(snakes))
        for c in snakes:
            buf += c
        buf.append(len(foods))
        for c in foods:
            buf += c
        out.append(bytes(buf))
    return out


# --- Zustand dekodieren (Tests, Testclient) --------------------------------


@dataclass
class SnakeView:
    sid: int
    color: str
    pattern: str
    radius: int
    flags: int
    direction: float
    name: str
    runs: list[list[tuple[int, int]]]


@dataclass
class LeaderEntry:
    sid: int
    score: int
    color: str
    name: str


@dataclass
class StatePart:
    tick: int
    part: int
    part_count: int
    self_info: SelfInfo | None = None
    leaderboard: list[LeaderEntry] = field(default_factory=list)
    snakes: list[SnakeView] = field(default_factory=list)
    foods: list[tuple[int, int, int, int]] = field(default_factory=list)


def decode_state(data: bytes) -> StatePart:
    off = _HEADER.size
    tick, part, count = _STATE_HEAD.unpack_from(data, off)
    off += _STATE_HEAD.size
    st = StatePart(tick, part, count)
    if part == 0:
        f, deaths, own, score, dash, rank, _alive, cam_x, cam_y, seq = _SELF.unpack_from(data, off)
        off += _SELF.size
        st.self_info = SelfInfo(f, deaths, own, score, dash / 255, rank, (cam_x, cam_y), seq)
        n_leaders = data[off]
        off += 1
        for _ in range(n_leaders):
            sid, score, rgb = _LEADER.unpack_from(data, off)
            off += _LEADER.size
            n = data[off]
            name = data[off + 1 : off + 1 + n].decode("utf-8")
            off += 1 + n
            st.leaderboard.append(LeaderEntry(sid, score, "#" + rgb.hex(), name))
    n_snakes = data[off]
    off += 1
    for _ in range(n_snakes):
        sid, rgb, pattern, radius, flags, direction = _SNAKE_HEAD.unpack_from(data, off)
        off += _SNAKE_HEAD.size
        n = data[off]
        name = data[off + 1 : off + 1 + n].decode("utf-8")
        off += 1 + n
        n_runs = data[off]
        off += 1
        runs = []
        for _ in range(n_runs):
            n_pts, x, y = _RUN_START.unpack_from(data, off)
            off += _RUN_START.size
            run = [(x, y)]
            for _ in range(n_pts - 1):
                dx, dy = _DELTA.unpack_from(data, off)
                off += _DELTA.size
                x, y = x + dx, y + dy
                run.append((x, y))
            runs.append(run)
        st.snakes.append(
            SnakeView(
                sid,
                "#" + rgb.hex(),
                PATTERNS[pattern] if pattern < len(PATTERNS) else "solid",
                radius,
                flags,
                direction / 256 * 2 * math.pi,
                name,
                runs,
            )
        )
    n_food = data[off]
    off += 1
    for _ in range(n_food):
        st.foods.append(_FOOD.unpack_from(data, off))
        off += _FOOD.size
    return st
