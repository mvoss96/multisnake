"""Kleiner UDP-Testclient: tritt bei, fährt Kreise, dasht ab und zu und gibt den Zustand aus.

Nach einem Game-over bestätigt er es und startet nach zwei Sekunden neu. Am Ende
schickt er LEAVE.

    cd backend && uv run python scripts/udp_client.py [--host H] [--port P] [--name N]
        [--view W H] [--seconds S] [--dump]
"""

import argparse
import socket
import sys
import time
from pathlib import Path

# Erlaubt `uv run python scripts/udp_client.py` aus backend/ heraus (Paket `game`).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from game import udp_protocol as up  # noqa: E402


def receive(sock: socket.socket, timeout: float) -> bytes | None:
    sock.settimeout(timeout)
    try:
        data, _ = sock.recvfrom(2048)
        return data
    except (TimeoutError, ConnectionResetError):
        # ConnectionResetError: Windows meldet so ein ICMP "Port unreachable".
        return None


def join(
    sock: socket.socket, addr: tuple[str, int], name: str, view: tuple[int, int]
) -> up.Welcome:
    """Handschlag: JOIN, CHALLENGE, JOIN mit Token, WELCOME (mit Wiederholung)."""
    token = bytes(up.TOKEN_SIZE)
    for _ in range(20):
        sock.sendto(up.encode_join(view[0], view[1], name, token), addr)
        data = receive(sock, 0.5)
        if data is None:
            continue
        msg_type = up.parse_header(data)
        if msg_type == up.CHALLENGE:
            token = up.decode_challenge(data) or token
        elif msg_type == up.WELCOME:
            return up.decode_welcome(data)
        elif msg_type == up.REJECT:
            sys.exit(f"abgewiesen, Grund {data[4]}")
    sys.exit("keine Antwort vom Server")


def print_state(parts: dict[int, up.StatePart], tick: int, size: int) -> None:
    first = parts.get(0)
    if first is None or first.self_info is None:
        print(f"tick {tick}: Teil 0 fehlt")
        return
    info = first.self_info
    count = first.part_count
    snakes = [s for p in parts.values() for s in p.snakes]
    foods = sum(len(p.foods) for p in parts.values())
    status = "lebt" if info.flags & up.SELF_ALIVE else "tot"
    if info.flags & up.SELF_GAME_OVER:
        status += f", GAME OVER (Tod {info.death_count})"
    board = ", ".join(f"{e.name}:{e.score}" for e in first.leaderboard)
    print(
        f"tick {tick}: {status}, Punkte {info.score}, Rang {info.rank}, "
        f"Kamera {info.cam}, Dash {info.dash_charge:.2f}, Seq {info.last_seq} | "
        f"{len(snakes)} Schlangen, {foods} Futter in Sicht | "
        f"{len(parts)}/{count} Datagramme, {size} Byte | Rangliste: {board}"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=47300)
    parser.add_argument("--name", default="UDP-Test")
    parser.add_argument("--view", type=int, nargs=2, default=(480, 360), metavar=("W", "H"))
    parser.add_argument("--seconds", type=float, default=20.0)
    parser.add_argument("--dump", action="store_true", help="jede Schlange einzeln ausgeben")
    args = parser.parse_args()

    addr = (args.host, args.port)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    view = (args.view[0], args.view[1])
    welcome = join(sock, addr, args.name, view)
    print(
        f"WELCOME: Session {welcome.session:#010x}, Feld {welcome.board_w}x{welcome.board_h}, "
        f"{welcome.tick_rate} Hz, Sicht {welcome.view_w}x{welcome.view_h}, "
        f"Timeout {welcome.timeout_ms} ms, {len(welcome.obstacles)} Hindernisse"
    )

    seq = 0
    dash_count = restart_count = ack = 0
    start = last_print = last_dash = time.monotonic()
    dead_since: float | None = None
    parts: dict[int, up.StatePart] = {}
    tick = -1
    size = 0
    while time.monotonic() - start < args.seconds:
        now = time.monotonic()
        seq += 1
        angle = (now - start) * 1.2  # langsamer Kreis
        if now - last_dash > 5.0:
            dash_count = (dash_count + 1) & 0xFF
            last_dash = now
        sock.sendto(
            up.encode_input(welcome.session, seq, angle, *view, dash_count, restart_count, ack),
            addr,
        )

        deadline = now + 1 / 30
        while (left := deadline - time.monotonic()) > 0:
            data = receive(sock, left)
            if data is None or up.parse_header(data) != up.STATE:
                continue
            part = up.decode_state(data)
            if part.tick < tick:
                continue  # verspätetes Datagramm eines alten Ticks
            if part.tick > tick:
                tick, parts, size = part.tick, {}, 0
            parts[part.part] = part
            size += len(data)

            info = parts[0].self_info if 0 in parts else None
            if info is not None and info.flags & up.SELF_GAME_OVER and ack != info.death_count:
                print(f"GAME OVER mit {info.score} Punkten")
                ack = info.death_count
                dead_since = time.monotonic()
            if info is not None and info.flags & up.SELF_ALIVE:
                dead_since = None

        if dead_since is not None and time.monotonic() - dead_since > 2.0:
            restart_count = (restart_count + 1) & 0xFF
            dead_since = time.monotonic() + 10  # nicht sofort erneut
            print("Neustart")

        if time.monotonic() - last_print >= 1.0 and parts:
            last_print = time.monotonic()
            print_state(parts, tick, size)
            if args.dump:
                for s in (s for p in parts.values() for s in p.snakes):
                    points = sum(len(r) for r in s.runs)
                    print(
                        f"    #{s.sid} {s.name} {s.color} r={s.radius} "
                        f"{points} Punkte {s.runs[0][:3]}"
                    )

    sock.sendto(up.encode_leave(welcome.session), addr)
    print("LEAVE gesendet")


if __name__ == "__main__":
    main()
