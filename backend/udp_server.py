"""UDP-Zugang: Sitzungen, Beitritts-Handschlag, Eingaben und Zustandsversand.

Spielt dieselbe GameRoom wie der WebSocket; UDP-Spieler sind normale menschliche
Spieler. Protokoll-Details in game/udp_protocol.py und docs/udp-protocol.md.
"""

import asyncio
import ctypes
import hashlib
import hmac
import secrets
import socket
import struct
import sys
import time
import uuid
from dataclasses import dataclass
from typing import cast

from game import config
from game import udp_protocol as up
from game.game_room import GameRoom
from game.player import HumanPlayer

Address = tuple[str, int]

_TOKEN_TIME = struct.Struct("<I")


def open_socket(port: int) -> socket.socket:
    """UDP-Socket an port binden.

    Unter Windows meldet ein ICMP "Port unreachable" (Client schon weg) sonst einen
    Fehler am Server-Socket, nach dem asyncio keine Datagramme mehr empfängt.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if sys.platform == "win32":
        # SIO_UDP_CONNRESET = FALSE; socket.ioctl kennt diesen Code nicht.
        off = ctypes.c_ulong(0)
        returned = ctypes.c_ulong(0)
        ctypes.windll.ws2_32.WSAIoctl(
            sock.fileno(),
            0x9800000C,
            ctypes.byref(off),
            4,
            None,
            0,
            ctypes.byref(returned),
            None,
            None,
        )
    sock.bind(("0.0.0.0", port))
    return sock


def _clamp_view(v: int) -> int:
    return max(config.UDP_VIEW_MIN, min(config.UDP_VIEW_MAX, v))


@dataclass
class UdpSession:
    addr: Address
    session_id: int
    player_id: str
    view_w: int
    view_h: int
    last_seen: float
    last_seq: int = 0
    dash_count: int = 0
    restart_count: int = 0
    death_count: int = 0
    game_over_pending: bool = False
    final_score: int = 0
    cam: tuple[int, int] = (0, 0)


class UdpServer(asyncio.DatagramProtocol):
    def __init__(
        self,
        room: GameRoom,
        max_players: int,
        max_packets_per_sec: int,
        secret: bytes | None = None,
    ) -> None:
        self.room = room
        self.max_players = max_players
        self.max_packets_per_sec = max_packets_per_sec
        self._secret = secret or secrets.token_bytes(32)
        self.transport: asyncio.DatagramTransport | None = None
        self.sessions: dict[Address, UdpSession] = {}
        self._by_player: dict[str, UdpSession] = {}
        # Ratenlimit je IP: (Fensterbeginn, Datagramme im Fenster).
        self._rate: dict[str, tuple[float, int]] = {}
        self._ids = up.SnakeIds()

    # --- asyncio-Schnittstelle ---------------------------------------------

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        # cast statt isinstance: der UDP-Transport von uvloop (Uvicorn unter Linux) erbt nicht
        # von asyncio.DatagramTransport, hat aber dieselbe Schnittstelle.
        self.transport = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: tuple[str | object, ...]) -> None:
        # Bei IPv6 hat addr vier Felder; Identität sind Host und Port.
        self.handle(data, (str(addr[0]), int(str(addr[1]))), time.monotonic())

    def _send(self, data: bytes, addr: Address) -> None:
        if self.transport is not None:
            self.transport.sendto(data, addr)

    # --- Eingang -----------------------------------------------------------

    def _rate_ok(self, ip: str, now: float) -> bool:
        start, count = self._rate.get(ip, (now, 0))
        if now - start >= 1.0:
            start, count = now, 0
        count += 1
        self._rate[ip] = (start, count)
        return not (0 < self.max_packets_per_sec < count)

    def handle(self, data: bytes, addr: Address, now: float) -> None:
        """Ein Datagramm verarbeiten; Ungültiges wird ohne Antwort verworfen."""
        if not self._rate_ok(addr[0], now):
            return
        msg_type = up.parse_header(data)
        if msg_type == up.JOIN:
            join = up.decode_join(data)
            if join is not None:
                self._on_join(join, addr, now)
        elif msg_type == up.INPUT:
            packet = up.decode_input(data)
            if packet is not None:
                self._on_input(packet, addr, now)
        elif msg_type == up.LEAVE:
            session_id = up.decode_leave(data)
            session = self.sessions.get(addr)
            if session is not None and session.session_id == session_id:
                self._remove(session)

    def _token(self, addr: Address, issued: int) -> bytes:
        stamp = _TOKEN_TIME.pack(issued)
        msg = f"{addr[0]}|{addr[1]}|".encode() + stamp
        return stamp + hmac.new(self._secret, msg, hashlib.sha256).digest()[:12]

    def _token_valid(self, token: bytes, addr: Address) -> bool:
        (issued,) = _TOKEN_TIME.unpack_from(token)
        age = time.time() - issued
        if not -1.0 <= age <= config.UDP_TOKEN_TTL_SECONDS:
            return False
        return hmac.compare_digest(token, self._token(addr, issued))

    def _welcome(self, session: UdpSession) -> bytes:
        return up.encode_welcome(
            session.session_id,
            self.room.board.width,
            self.room.board.height,
            config.TICK_RATE,
            session.view_w,
            session.view_h,
            round(config.UDP_TIMEOUT_SECONDS * 1000),
            self.room.obstacles,
        )

    def _on_join(self, join: up.JoinRequest, addr: Address, now: float) -> None:
        existing = self.sessions.get(addr)
        if existing is not None:
            # WELCOME ging verloren: erneut senden (Adresse ist schon bestätigt).
            self._send(self._welcome(existing), addr)
            return
        if not self._token_valid(join.token, addr):
            # Antwort (20 Byte) ist kleiner als das JOIN (64 Byte): keine Verstärkung.
            self._send(up.encode_challenge(self._token(addr, int(time.time()))), addr)
            return
        if 0 < self.max_players <= len(self.sessions):
            self._send(up.encode_reject(up.REJECT_FULL), addr)
            return
        player_id = f"udp-{uuid.uuid4()}"
        name = join.name.strip()[:20] or "Spieler"
        player = self.room.add_human_player(player_id, name=name)
        assert player.snake is not None
        head = player.snake.head()

        session = UdpSession(
            addr=addr,
            session_id=secrets.randbits(32) or 1,
            player_id=player_id,
            view_w=_clamp_view(join.view_w),
            view_h=_clamp_view(join.view_h),
            last_seen=now,
            cam=(round(head.x), round(head.y)),
        )
        self.sessions[addr] = session
        self._by_player[player_id] = session
        self._send(self._welcome(session), addr)

    def _on_input(self, packet: up.InputPacket, addr: Address, now: float) -> None:
        session = self.sessions.get(addr)
        if session is None or session.session_id != packet.session:
            # REJECT (8 Byte) ist kleiner als das INPUT (20 Byte).
            self._send(up.encode_reject(up.REJECT_UNKNOWN_SESSION), addr)
            return
        session.last_seen = now
        # Doppelte und überholte Datagramme ändern nichts außer dem Lebenszeichen.
        if packet.seq <= session.last_seq:
            return
        session.last_seq = packet.seq
        # Sichtgröße kommt in jedem INPUT, damit der Client mit der Schlange herauszoomen kann.
        session.view_w = _clamp_view(packet.view_w)
        session.view_h = _clamp_view(packet.view_h)
        player = self.room.players.get(session.player_id)
        if not isinstance(player, HumanPlayer):
            return
        if packet.angle is not None:
            player.set_direction(packet.angle)
        if packet.dash_count != session.dash_count:
            session.dash_count = packet.dash_count
            if player.snake is not None:
                player.snake.try_dash()
        if packet.restart_count != session.restart_count:
            session.restart_count = packet.restart_count
            if player.snake is None:
                self.room.respawn_player(session.player_id)
                session.game_over_pending = False
        if session.game_over_pending and packet.game_over_ack == session.death_count:
            session.game_over_pending = False

    def _remove(self, session: UdpSession) -> None:
        self.sessions.pop(session.addr, None)
        self._by_player.pop(session.player_id, None)
        self.room.remove_player(session.player_id)

    # --- Ausgang (einmal je Tick aus main.broadcast_tick) ------------------

    def on_game_over(self, events: list[tuple[str, int]]) -> None:
        for player_id, score in events:
            session = self._by_player.get(player_id)
            if session is not None:
                session.death_count = (session.death_count + 1) & 0xFF
                session.game_over_pending = True
                session.final_score = score

    def send_states(self, now: float) -> None:
        for session in list(self.sessions.values()):
            if now - session.last_seen > config.UDP_TIMEOUT_SECONDS:
                self._remove(session)
        self._rate = {ip: v for ip, v in self._rate.items() if now - v[0] < 1.0}
        if not self.sessions:
            return

        frame = up.build_frame(
            self.room, self._ids, config.UDP_BODY_STEP, config.UDP_LEADERBOARD_SIZE
        )
        margin = config.SNAKE_MAX_RADIUS + 2 * config.UDP_BODY_STEP
        for session in self.sessions.values():
            player = self.room.players.get(session.player_id)
            snake = player.snake if player is not None else None
            flags = up.SELF_PAUSED if frame.paused else 0
            if session.game_over_pending:
                flags |= up.SELF_GAME_OVER
            if snake is not None:
                head = snake.head()
                session.cam = (round(head.x), round(head.y))
                flags |= up.SELF_ALIVE
                flags |= up.SELF_DASHING if snake.dash_time_remaining > 0 else 0
                flags |= up.SELF_INVULNERABLE if snake.invulnerable else 0
            own = frame.snakes.get(snake.id) if snake is not None else None
            info = up.SelfInfo(
                flags=flags,
                death_count=session.death_count,
                own_snake_id=own.sid if own is not None else 0,
                score=snake.score if snake is not None else session.final_score,
                dash_charge=snake.dash_charge if snake is not None else 0.0,
                rank=frame.ranks.get(snake.id, 0) if snake is not None else 0,
                cam=session.cam,
                last_seq=session.last_seq,
            )
            for datagram in up.encode_state(
                frame,
                snake.id if snake is not None else None,
                info,
                (session.view_w, session.view_h),
                config.UDP_MAX_STATE_PARTS,
                margin,
            ):
                self._send(datagram, session.addr)
