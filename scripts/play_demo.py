#!/usr/bin/env python
"""Play a whole game of Guessbnb against a running server. F3 step 7.

Not a test — a run you do with your eyes open, kept in a file so that F4, F5 and F6 each have
something to be accepted against (roadmap #L267: it "serves as manual acceptance for every
subsequent phase"). The harness it is built from is `tests/wsclient.py` turned the right way
round: there the assertions drive the socket, here the game does and the printing is the product.

    uvicorn src.api.main:app --port 8000       # NO --reload: it restarts the process on every save,
                                               # and rooms live in RAM, so a save mid-round cancels the
                                               # round's deadline and the game appears to freeze
    python scripts/play_demo.py --players 3 --rounds 3

Every frame every seat receives is printed with its `seq`, in arrival order, so the fan-out is
visible as it happens: `round_started` carries a `listing` with no price in it, `guess_count`
counts heads and never values (#L127), and the last round's reveal closes itself with nobody
pressing anything — which is the part worth watching.

Exit status: 0 only if every seat saw exactly one `game_finished`. Anything else is 1, so
`play_demo.py && echo ok` is a real gate, and a connection problem is 2 so a forgotten server is
not mistaken for a broken game.

Guesses are spread evenly across `PRICE_BAND` and chosen without knowing anything about the
listing: this script is a client, not an oracle, and the spread is what makes the scoreboard
non-trivial (step 6's first run scored everyone 0, which proves plumbing but not arithmetic).
"""

import argparse
import asyncio
import contextlib
import json
import sys
import time
from pathlib import Path

import websockets

# `python scripts/play_demo.py` puts scripts/ on sys.path, not the repo root. The bounds below are
# the server's own, so importing them beats retyping "3..10" somewhere it can go stale.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import MAX_PLAYERS, PRICE_BAND, REVEAL_SECONDS, ROUND_SECONDS, ROUNDS_RANGE  # noqa: E402

# A print must never be able to kill a reader. The first run proved it can: the Windows console is
# cp1250, which has no arrow in it, so formatting one `round_ended` raised UnicodeEncodeError inside
# all three pumps at once and the game looked like it had stalled mid-round.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

LO, HI = PRICE_BAND


def spread(players: int) -> list[int]:
    """One distinct in-band guess per seat, evenly spaced. No knowledge of the listing involved."""
    return [round(LO + (HI - LO) * (i + 1) / (players + 1)) for i in range(players)]


def brief(frame: dict) -> str:
    """The one line per event that makes a live game readable. Never the payload dump: a dump of
    `round_started` is how somebody would miss that `listing` carries no price."""
    kind, data = frame.get("t"), frame.get("data") or {}
    if kind == "room_joined":
        return f"room {data.get('room_state', {}).get('code')} · you are {data.get('you', {}).get('role')}"
    if kind == "player_joined":
        return str(data.get("display_name"))
    if kind == "lobby_updated":
        return f"{len(data.get('players', []))} seated · {data.get('settings', {})}"
    if kind == "game_started":
        return f"{data.get('rounds_total')} rounds in {data.get('city')}"
    if kind == "round_started":
        listing = data.get("listing") or {}
        return (f"round {data.get('round_no')}/{data.get('rounds_total')} token {data.get('round')} · "
                f"{listing.get('name')} [{', '.join(sorted(listing))}]")
    if kind == "guess_ack":
        return f"round {data.get('round_no')} accepted"
    if kind == "guess_count":
        return f"{data.get('n')}/{data.get('of')} in — values not sent"
    if kind == "round_ended":
        rows = ", ".join(f"{r['display_name']} {r['guess']} -> +{r['points']}" for r in data.get("results", []))
        return f"answer {data.get('actual_price')} · {rows}"
    if kind == "game_finished":
        rows = " | ".join(f"{s['display_name']} {s['score']}" for s in data.get("standings", []))
        return f"{rows} · persisted={data.get('persisted')}"
    if kind == "error":
        return f"{data.get('code')}: {data.get('message')}"
    return ""


class Client:
    """One seat: a socket, a reader that prints, and the frames it was kind enough to keep."""

    def __init__(self, name: str, ws):
        self.name, self.ws = name, ws
        self.frames: list[tuple[float, dict]] = []
        self.task: asyncio.Task | None = None

    def start(self) -> None:
        self.task = asyncio.create_task(self.pump())

    async def pump(self) -> None:
        try:
            async for raw in self.ws:
                frame = json.loads(raw)
                self.frames.append((time.monotonic(), frame))
                print(f"{str(frame.get('seq', '-')):>4}  {self.name:<5} {frame.get('t', '?'):<14} "
                      f"{brief(frame)}", flush=True)
        except Exception as exc:                                  # socket closed or died
            print(f"       {self.name:<5} SOCKET CLOSED ({type(exc).__name__})", flush=True)

    async def send(self, kind: str, **data) -> None:
        await self.ws.send(json.dumps({"t": kind, "seq": 0, "data": data}))

    def payloads(self, kind: str) -> list[dict]:
        return [frame["data"] for (_when, frame) in self.frames if frame.get("t") == kind]

    def kinds(self) -> list[str]:
        return [frame.get("t") for (_when, frame) in self.frames]

    def stop(self) -> None:
        if self.task:
            self.task.cancel()

    async def wait(self, kind: str, nth: int = 1, timeout: float = 45.0) -> dict:
        """The nth payload of a kind. Raises with what DID arrive, because a demo that prints
        'timed out' and nothing else sends you reading the server log by hand."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            seen = self.payloads(kind)
            if len(seen) >= nth:
                return seen[nth - 1]
            await asyncio.sleep(0.05)
        raise TimeoutError(f"{self.name} never received #{nth} '{kind}' "
                           f"(saw {self.kinds()}); waited {timeout:.0f} s")


async def play(url: str, players: int, rounds: int, city: str, linger: float) -> int:
    async with contextlib.AsyncExitStack() as stack:
        seats = [Client(f"p{i + 1}", await stack.enter_async_context(websockets.connect(url)))
                 for i in range(players)]
        for seat in seats:
            seat.start()

        host = seats[0]
        bets = spread(players)
        print(f"\nseating {players} clients on {url}")
        await host.send("create_room", display_name=host.name)
        code = (await host.wait("room_joined"))["room_state"]["code"]
        for seat in seats[1:]:
            await seat.send("join_room", code=code, display_name=seat.name)
        await asyncio.sleep(0.2 * players)              # one lobby_updated per join, in order

        try:
            await host.send("set_settings", city=city, rounds=rounds)
            await host.send("start_game")
            print(f"room {code}: {rounds} rounds in {city}, guesses {bets}\n")

            per_round = ROUND_SECONDS + REVEAL_SECONDS + 5   # a round nobody guesses still closes
            for n in range(1, rounds + 1):
                opened = await host.wait("round_started", n, timeout=per_round)
                for seat, price in zip(seats, bets):
                    await seat.send("submit_guess", round=opened["round"], price=price)
                await host.wait("round_ended", n, timeout=per_round)
                if n < rounds:
                    if linger:
                        await asyncio.sleep(linger)
                    # Shortens the reveal; the armed timer may get there first, which is also fine.
                    await host.send("next_round")
                else:
                    print("\nnobody presses anything now: the last reveal closes itself "
                          f"({REVEAL_SECONDS} s) and the game ends", flush=True)

            # The last round's reveal has to expire, so this is the one wait that is slow on purpose.
            await host.wait("game_finished", 1, timeout=REVEAL_SECONDS + 10)
            # And then the fan-out, which the host cannot testify for. The first run stopped here,
            # cancelled the other seats' readers, and reported the server as having broadcast to one
            # seat only — which was this script losing their last frame in the teardown, not the
            # room failing to send it. Every seat gets its own beat before anyone is believed.
            for seat in seats[1:]:
                await seat.wait("game_finished", 1, timeout=3.0)
        except TimeoutError as exc:
            print(f"\nFAIL  {exc}\n      the frames above are the whole story; nothing was hidden")
            return 1
        finally:
            # Sockets close when the stack unwinds; the readers still have to be told, or the loop
            # shuts down over their heads and asyncio reports a pending task instead of a result.
            for seat in seats:
                seat.stop()

        misses = [seat.name for seat in seats if len(seat.payloads("game_finished")) != 1]
        print()
        if misses:
            print(f"FAIL  no single game_finished for: {', '.join(misses)}")
            for seat in seats:
                print(f"      {seat.name}: {seat.kinds()}")
            return 1
        print("OK    every seat reached game_finished")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws")
    parser.add_argument("--players", type=int, default=3, help=f"2..{MAX_PLAYERS}")
    parser.add_argument("--rounds", type=int, default=3,
                        help=f"{ROUNDS_RANGE[0]}..{ROUNDS_RANGE[1]}")
    parser.add_argument("--city", default="Prague", help="must have >= --rounds listings in band")
    parser.add_argument("--linger", type=float, default=0.0,
                        help=f"seconds to read each reveal before pressing next_round "
                             f"(the last one always takes its {REVEAL_SECONDS} s)")
    args = parser.parse_args()

    if not 2 <= args.players <= MAX_PLAYERS:
        print(f"--players must be 2..{MAX_PLAYERS}", file=sys.stderr)
        return 2
    if not ROUNDS_RANGE[0] <= args.rounds <= ROUNDS_RANGE[1]:
        print(f"--rounds must be {ROUNDS_RANGE[0]}..{ROUNDS_RANGE[1]}", file=sys.stderr)
        return 2

    started = time.monotonic()
    try:
        # play() owns its sockets and its readers and closes both; every failure path there returns
        # a code rather than raising, so there is nothing to clean up from out here.
        code = asyncio.run(play(args.url, args.players, args.rounds, args.city, args.linger))
    except (OSError, websockets.exceptions.InvalidStatus) as exc:
        print(f"\ncannot reach {args.url}: {type(exc).__name__}: {exc}\n"
              f"start the server first:  uvicorn src.api.main:app", file=sys.stderr)
        return 2
    except TimeoutError as exc:
        # The lobby waits sit outside play()'s guarded game loop, and a demo that ends in a
        # traceback tells you less than one that says what it never received.
        print(f"\nFAIL  {exc}", file=sys.stderr)
        return 1
    print(f"\n{'game finished' if code == 0 else 'did not finish'} in "
          f"{time.monotonic() - started:.0f} s — exit {code}")
    return code


if __name__ == "__main__":
    sys.exit(main())
