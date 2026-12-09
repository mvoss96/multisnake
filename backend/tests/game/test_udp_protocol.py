import math

from game import udp_protocol as up
from game.food import Food
from game.game_room import GameRoom
from game.vector import Vector2

from ..conftest import SpawnSnakeAt


def _self_info(cam: tuple[int, int]) -> up.SelfInfo:
    return up.SelfInfo(
        flags=up.SELF_ALIVE,
        death_count=0,
        own_snake_id=0,
        score=0,
        dash_charge=1.0,
        rank=1,
        cam=cam,
        last_seq=0,
    )


def _encode(room: GameRoom, own_key: str | None, cam: tuple[int, int], view: int) -> list[bytes]:
    frame = up.build_frame(room, up.SnakeIds(), 10.0, 5)
    return up.encode_state(frame, own_key, _self_info(cam), (view, view), 4, 30.0)


def test_join_round_trip_has_fixed_size() -> None:
    data = up.encode_join(400, 300, "Bob", bytes(range(16)))
    assert len(data) == up.JOIN_SIZE
    assert up.parse_header(data) == up.JOIN
    join = up.decode_join(data)
    assert join == up.JoinRequest(400, 300, bytes(range(16)), "Bob")


def test_join_name_is_cut_at_a_utf8_character_boundary() -> None:
    data = up.encode_join(1, 1, "ä" * 40)
    join = up.decode_join(data)
    assert join is not None
    assert join.name == "ä" * 16


def test_wrong_magic_version_or_length_is_rejected() -> None:
    data = up.encode_join(1, 1, "x")
    assert up.parse_header(b"XX" + data[2:]) is None
    assert up.parse_header(data[:2] + b"\x01" + data[3:]) is None  # Version 1
    assert up.parse_header(b"MS") is None
    assert up.decode_join(data[:-1]) is None
    assert up.decode_input(up.encode_input(1, 1, 0.5, 400, 300) + b"\x00") is None


def test_input_with_nan_or_inf_angle_carries_no_angle() -> None:
    for bad in (math.nan, math.inf, -math.inf):
        packet = up.decode_input(up.encode_input(7, 3, bad, 400, 300, 1, 2, 3))
        assert packet == up.InputPacket(7, 3, None, 400, 300, 1, 2, 3)


def test_input_round_trip() -> None:
    packet = up.decode_input(up.encode_input(7, 3, 1.5, 400, 300, 4, 5, 6))
    assert packet is not None
    assert packet.angle is not None and abs(packet.angle - 1.5) < 1e-6
    assert (packet.session, packet.seq, packet.dash_count) == (7, 3, 4)
    assert (packet.view_w, packet.view_h) == (400, 300)


def test_challenge_and_reject_are_smaller_than_their_requests() -> None:
    assert len(up.encode_challenge(bytes(16))) < up.JOIN_SIZE
    assert len(up.encode_reject(up.REJECT_UNKNOWN_SESSION)) < up.INPUT_SIZE


def test_state_round_trip_own_snake_first_with_head(
    game_room: GameRoom, spawn_snake_at: SpawnSnakeAt
) -> None:
    me = spawn_snake_at("me", 150, 150)
    other = spawn_snake_at("other", 170, 150)
    assert me.snake is not None and other.snake is not None
    me.snake.points = [Vector2(150 - i * 3, 150) for i in range(20)]
    game_room.food_manager.foods = {"f": Food("f", Vector2(160, 160), 2, 5.0, 10.0)}

    datagrams = _encode(game_room, me.snake.id, (150, 150), 200)
    assert len(datagrams) == 1
    st = up.decode_state(datagrams[0])
    assert (st.part, st.part_count) == (0, 1)
    assert st.self_info is not None and st.self_info.cam == (150, 150)
    assert [s.name for s in st.snakes] == ["Player", "Player (2)"]
    own = st.snakes[0]
    assert own.flags & up.SNAKE_HEAD
    assert own.runs[0][0] == (150, 150)
    assert own.runs[0][-1] == (150 - 19 * 3, 150)
    # Ausgedünnt: aufeinanderfolgende Punkte mindestens 10 Einheiten auseinander (außer Schwanz).
    xs = [p[0] for p in own.runs[0]]
    assert all(a - b >= 10 for a, b in zip(xs[:-2], xs[1:-1], strict=True))
    assert st.foods == [(160, 160, 2, 128)]
    assert [e.name for e in st.leaderboard] == ["Player", "Player (2)"]


def test_state_leaves_out_what_is_outside_the_view(
    game_room: GameRoom, spawn_snake_at: SpawnSnakeAt
) -> None:
    me = spawn_snake_at("me", 50, 50)
    spawn_snake_at("far", 250, 250)
    assert me.snake is not None
    game_room.food_manager.foods = {
        "near": Food("near", Vector2(60, 60), 1, 5.0, 10.0),
        "far": Food("far", Vector2(260, 260), 1, 5.0, 10.0),
    }
    st = up.decode_state(_encode(game_room, me.snake.id, (50, 50), 100)[0])
    assert len(st.snakes) == 1
    assert [(f[0], f[1]) for f in st.foods] == [(60, 60)]


def test_body_jump_beyond_int8_starts_a_new_run(
    game_room: GameRoom, spawn_snake_at: SpawnSnakeAt
) -> None:
    me = spawn_snake_at("me", 100, 100)
    assert me.snake is not None
    me.snake.points = [Vector2(100, 100), Vector2(110, 100), Vector2(250, 100), Vector2(260, 100)]
    st = up.decode_state(_encode(game_room, me.snake.id, (150, 100), 1000)[0])
    assert st.snakes[0].runs == [[(100, 100), (110, 100)], [(250, 100), (260, 100)]]


def test_large_state_is_split_into_datagrams_of_at_most_1200_bytes(
    game_room: GameRoom, spawn_snake_at: SpawnSnakeAt
) -> None:
    for n in range(12):
        player = spawn_snake_at(f"p{n}", 20 + n * 20, 20)
        assert player.snake is not None
        # Senkrechte Schlangen mit 60 ausgedünnten Punkten (je ~140 Byte).
        player.snake.points = [Vector2(20 + n * 20, 20 + i * 5) for i in range(120)]
    datagrams = _encode(game_room, None, (150, 300), 2000)
    assert 1 < len(datagrams) <= 4
    assert all(len(d) <= up.MAX_DATAGRAM for d in datagrams)
    parts = [up.decode_state(d) for d in datagrams]
    assert [p.part for p in parts] == list(range(len(parts)))
    assert {p.part_count for p in parts} == {len(parts)}
    assert sum(len(p.snakes) for p in parts) == 12


def test_snake_ids_are_stable_and_freed() -> None:
    ids = up.SnakeIds()
    a = ids.get("a")
    assert ids.get("a") == a
    b = ids.get("b")
    assert b != a
    ids.keep_only({"b"})
    assert ids.get("b") == b
