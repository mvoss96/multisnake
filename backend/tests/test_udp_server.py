import asyncio
import math
from typing import Any

import pytest

import main
from game import config
from game import udp_protocol as up
from game.bot import DecisionContext
from game.game_room import GameRoom
from game.player import HumanPlayer
from udp_server import UdpServer, UdpSession

ADDR = ("10.0.0.5", 40000)


class FakeTransport(asyncio.DatagramTransport):
    """Sammelt gesendete Datagramme statt sie zu verschicken."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[bytes, Any]] = []

    def sendto(self, data: Any, addr: Any = None) -> None:
        self.sent.append((bytes(data), addr))


def _server(room: GameRoom, max_players: int = 10, rate: int = 1000) -> UdpServer:
    server = UdpServer(room, max_players, rate, secret=b"k" * 32)
    server.connection_made(FakeTransport())
    return server


def _sent(server: UdpServer) -> list[tuple[bytes, Any]]:
    assert isinstance(server.transport, FakeTransport)
    return server.transport.sent


def _join(server: UdpServer, addr: tuple[str, int] = ADDR, name: str = "Uno") -> UdpSession:
    """Vollständiger Handschlag: JOIN ohne Token, CHALLENGE, JOIN mit Token."""
    server.handle(up.encode_join(400, 300, name), addr, 0.0)
    token = up.decode_challenge(_sent(server)[-1][0])
    assert token is not None
    server.handle(up.encode_join(400, 300, name, token), addr, 0.0)
    return server.sessions[addr]


def _player(room: GameRoom, session: UdpSession) -> HumanPlayer:
    player = room.players.get(session.player_id)
    assert isinstance(player, HumanPlayer)
    return player


def _direction(room: GameRoom, player: HumanPlayer) -> float | None:
    ctx: DecisionContext = {
        "board": room.board,
        "foods": [],
        "other_snakes": [],
        "obstacles": [],
    }
    return player.get_input_direction(ctx)


def test_join_without_token_only_gets_a_smaller_challenge(game_room: GameRoom) -> None:
    server = _server(game_room)
    request = up.encode_join(400, 300, "Uno")
    server.handle(request, ADDR, 0.0)
    [(reply, addr)] = _sent(server)
    assert addr == ADDR
    assert up.parse_header(reply) == up.CHALLENGE
    assert len(reply) < len(request)
    assert server.sessions == {}
    assert game_room.players.all() == []


def test_join_with_token_creates_player_and_sends_welcome(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    reply = _sent(server)[-1][0]
    assert up.parse_header(reply) == up.WELCOME
    welcome = up.decode_welcome(reply)
    assert welcome.session == session.session_id
    assert (welcome.view_w, welcome.view_h) == (400, 300)
    assert welcome.board_w == 300
    assert _player(game_room, session).name == "Uno"


def test_token_for_another_address_is_not_accepted(game_room: GameRoom) -> None:
    server = _server(game_room)
    server.handle(up.encode_join(400, 300, "x"), ADDR, 0.0)
    token = up.decode_challenge(_sent(server)[-1][0])
    assert token is not None
    server.handle(up.encode_join(400, 300, "x", token), ("10.0.0.6", 40000), 0.0)
    assert up.parse_header(_sent(server)[-1][0]) == up.CHALLENGE
    assert server.sessions == {}


def test_expired_token_is_not_accepted(
    game_room: GameRoom, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _server(game_room)
    server.handle(up.encode_join(400, 300, "x"), ADDR, 0.0)
    token = up.decode_challenge(_sent(server)[-1][0])
    assert token is not None
    real_time = __import__("time").time
    monkeypatch.setattr(
        "udp_server.time.time", lambda: real_time() + config.UDP_TOKEN_TTL_SECONDS + 2
    )
    server.handle(up.encode_join(400, 300, "x", token), ADDR, 0.0)
    assert server.sessions == {}


def test_repeated_join_resends_welcome_without_second_player(game_room: GameRoom) -> None:
    server = _server(game_room)
    _join(server)
    server.handle(up.encode_join(400, 300, "Uno"), ADDR, 0.0)
    assert up.parse_header(_sent(server)[-1][0]) == up.WELCOME
    assert len(game_room.players.all()) == 1


def test_view_size_is_clamped(game_room: GameRoom) -> None:
    server = _server(game_room)
    server.handle(up.encode_join(1, 60000, "x"), ADDR, 0.0)
    token = up.decode_challenge(_sent(server)[-1][0])
    assert token is not None
    server.handle(up.encode_join(1, 60000, "x", token), ADDR, 0.0)
    session = server.sessions[ADDR]
    assert (session.view_w, session.view_h) == (config.UDP_VIEW_MIN, config.UDP_VIEW_MAX)


def test_input_changes_view_size_for_following_states(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    server.handle(up.encode_input(session.session_id, 1, None, 900, 50000), ADDR, 0.0)
    assert (session.view_w, session.view_h) == (900, config.UDP_VIEW_MAX)
    # Überholtes INPUT ändert die Sicht nicht zurück.
    server.handle(up.encode_input(session.session_id, 1, None, 300, 300), ADDR, 0.0)
    assert session.view_w == 900


def test_server_full_rejects(game_room: GameRoom) -> None:
    server = _server(game_room, max_players=1)
    _join(server)
    other = ("10.0.0.7", 1)
    server.handle(up.encode_join(400, 300, "x"), other, 0.0)
    token = up.decode_challenge(_sent(server)[-1][0])
    assert token is not None
    server.handle(up.encode_join(400, 300, "x", token), other, 0.0)
    assert _sent(server)[-1][0] == up.encode_reject(up.REJECT_FULL)
    assert len(server.sessions) == 1


def test_input_sets_direction_and_ignores_old_or_duplicate_packets(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    player = _player(game_room, session)
    sid = session.session_id

    server.handle(up.encode_input(sid, 5, 1.0, 400, 300), ADDR, 0.0)
    assert _direction(game_room, player) == pytest.approx(1.0)
    server.handle(up.encode_input(sid, 4, 2.0, 400, 300), ADDR, 0.0)  # überholt
    server.handle(up.encode_input(sid, 5, 2.0, 400, 300), ADDR, 0.0)  # doppelt
    assert _direction(game_room, player) == pytest.approx(1.0)
    server.handle(up.encode_input(sid, 6, math.nan, 400, 300), ADDR, 0.0)
    assert _direction(game_room, player) == pytest.approx(1.0)


def test_dash_counter_triggers_one_dash_per_change(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    snake = _player(game_room, session).snake
    assert snake is not None
    server.handle(up.encode_input(session.session_id, 1, None, 400, 300, dash_count=1), ADDR, 0.0)
    assert snake.dash_time_remaining > 0
    snake.dash_time_remaining = 0.0
    snake.dash_charge = 1.0
    # Gleicher Zähler in neuerem Paket: kein zweiter Dash.
    server.handle(up.encode_input(session.session_id, 2, None, 400, 300, dash_count=1), ADDR, 0.0)
    assert snake.dash_time_remaining == 0.0


def test_input_with_unknown_session_gets_small_reject(game_room: GameRoom) -> None:
    server = _server(game_room)
    request = up.encode_input(123, 1, 0.0, 400, 300)
    server.handle(request, ADDR, 0.0)
    [(reply, _)] = _sent(server)
    assert reply == up.encode_reject(up.REJECT_UNKNOWN_SESSION)
    assert len(reply) < len(request)


def test_garbage_is_dropped_silently(game_room: GameRoom) -> None:
    server = _server(game_room)
    for junk in (b"", b"MS", b"\x00" * 64, b"MS\x02\x02short", b"MS\x02\x7f" + bytes(60)):
        server.handle(junk, ADDR, 0.0)
    assert _sent(server) == []


def test_rate_limit_drops_datagrams_per_ip(game_room: GameRoom) -> None:
    server = _server(game_room, rate=3)
    for port in range(5):
        server.handle(up.encode_join(400, 300, "x"), ("10.0.0.9", port), 0.0)
    assert len(_sent(server)) == 3
    server.handle(up.encode_join(400, 300, "x"), ("10.0.0.9", 9), 1.5)
    assert len(_sent(server)) == 4


def test_silent_client_leaves_after_timeout(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    server.handle(up.encode_input(session.session_id, 1, None, 400, 300), ADDR, 4.0)
    server.send_states(4.0 + config.UDP_TIMEOUT_SECONDS - 0.1)
    assert ADDR in server.sessions
    server.send_states(4.0 + config.UDP_TIMEOUT_SECONDS + 0.1)
    assert server.sessions == {}
    assert game_room.players.get(session.player_id) is None


def test_leave_removes_player(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    server.handle(up.encode_leave(session.session_id ^ 1), ADDR, 0.0)
    assert ADDR in server.sessions
    server.handle(up.encode_leave(session.session_id), ADDR, 0.0)
    assert server.sessions == {}


def _last_self(server: UdpServer) -> up.SelfInfo:
    states = [d for d, _ in _sent(server) if up.parse_header(d) == up.STATE]
    info = up.decode_state(states[-1]).self_info
    assert info is not None
    return info


def test_game_over_is_repeated_until_acknowledged_then_restart(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    player = _player(game_room, session)
    assert player.snake is not None
    player.snake.score = 7
    player.snake.alive = False
    server.on_game_over(game_room.tick(config.TICK_DT))
    assert player.snake is None

    for _ in range(2):
        server.send_states(0.0)
        info = _last_self(server)
        assert info.flags & up.SELF_GAME_OVER
        assert not info.flags & up.SELF_ALIVE
        assert (info.death_count, info.score) == (1, 7)

    server.handle(
        up.encode_input(session.session_id, 1, None, 400, 300, game_over_ack=1), ADDR, 0.0
    )
    server.send_states(0.0)
    assert not _last_self(server).flags & up.SELF_GAME_OVER

    server.handle(
        up.encode_input(session.session_id, 2, None, 400, 300, restart_count=1), ADDR, 0.0
    )
    assert player.snake is not None
    server.send_states(0.0)
    assert _last_self(server).flags & up.SELF_ALIVE


def test_restart_counter_does_nothing_while_alive(game_room: GameRoom) -> None:
    server = _server(game_room)
    session = _join(server)
    snake = _player(game_room, session).snake
    server.handle(
        up.encode_input(session.session_id, 1, None, 400, 300, restart_count=1), ADDR, 0.0
    )
    assert _player(game_room, session).snake is snake


@pytest.mark.asyncio
async def test_broadcast_tick_sends_state_to_udp_players(monkeypatch: pytest.MonkeyPatch) -> None:
    room = GameRoom(config)
    server = _server(room)
    monkeypatch.setattr(main, "game_room", room)
    monkeypatch.setattr(main, "connections", {})
    monkeypatch.setattr(main, "udp_server", server)
    session = _join(server)
    server.handle(up.encode_input(session.session_id, 1, None, 400, 300), ADDR, 0.0)
    session.last_seen = float("inf")  # kein Timeout gegen die echte Uhr
    _sent(server).clear()

    await main.broadcast_tick()

    states = [d for d, _ in _sent(server)]
    assert states and all(up.parse_header(d) == up.STATE for d in states)
    assert all(len(d) <= up.MAX_DATAGRAM for d in states)
    parts = [up.decode_state(d) for d in states]
    info = parts[0].self_info
    assert info is not None and info.flags & up.SELF_ALIVE
    assert info.own_snake_id in {s.sid for p in parts for s in p.snakes}
