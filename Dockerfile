# Guessbnb — one container, one process, --workers 1.
#
# The assignment names Docker ("Celá aplikace musí být plně kontejnerizována pomocí nástroje Docker"),
# and the roadmap calls it "the cheapest mandated item on the list" — so it is here, and it is small on
# purpose. What the image has to get right, in order of how badly it fails if it does not:
#
#   1. ONE worker. `app.state.rooms` is a plain dict in this process, so four workers means four
#      registries behind one port and a player who created a room on one is told NO_ROOM by another.
#      `--workers 1` is therefore not in a CMD that can be edited at run time — it is written out, and
#      the README says why (roadmap #L252 asked for exactly that).
#   2. NOT a data or secrets carrier. `data/` is gitignored and holds the development database; `.env`
#      holds GUESSBNB_SECRET. Both are excluded by .dockerignore, so neither can be baked in by an
#      accidental `COPY . .`. The database arrives at run time as a NAMED volume, and the secret as an
#      environment variable. A container with the dev database in it is a container that cannot be
#      thrown away. A named volume rather than a bind mount, because of the user below: a bind mount puts
#      host permissions between uid 1000 and its own database, and what the host does with a missing
#      directory is engine-specific (Docker Desktop for Windows made it writable and a registration landed
#      in it; a root-run Linux daemon would make it root-owned, which this user cannot write into). A named
#      volume is initialised from this image's own /app/data, ownership included, so the run command does
#      not depend on the engine. Checked: a container seeded through a named volume was removed and a fresh
#      one on the same volume still found its database.
#   3. Not root, and not the dev toolchain. pytest, websockets and httpx are test-only; installing them
#      here would ship a test runner inside the thing being graded. `uvicorn[standard]` is what brings
#      the WebSocket protocol — bare uvicorn answers /healthz and then refuses every /ws upgrade.
#
# Build and run (README repeats this, and explains the named volume):
#   docker build -t guessbnb .
#   docker run --rm --name guessbnb -p 8000:8000 -v guessbnb-data:/app/data guessbnb
#   docker exec guessbnb python scripts/seed.py

FROM python:3.11-slim

# PYTHONUNBUFFERED so log lines reach `docker logs` as they happen rather than when a buffer fills —
# which matters because the room's diagnostics are the only window into a game that is stuck.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Requirements first: this layer is cached until a dependency changes, so editing a .py does not
# reinstall the world.
COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY src ./src
COPY scripts ./scripts

# `data` must exist and be writable by the unprivileged user below: db.connect() creates the folder if
# it is missing, but it cannot create a folder it has no right to create. Without this a container
# started without a volume dies at startup instead of serving an empty database.
RUN useradd --create-home --shell /usr/sbin/nologin guessbnb \
    && mkdir -p /app/data \
    && chown -R guessbnb:guessbnb /app
USER guessbnb

EXPOSE 8000

# An exec array, so uvicorn is PID 1 and `docker stop` signals it directly. Shelling this through
# /bin/sh would put a process in front that does not forward SIGTERM: the container would idle for the
# full 10 s and be SIGKILLed without ever running the lifespan shutdown.
#
# What that shutdown does today: uvicorn's graceful stop exits `lifespan`, whose finally calls
# `supervisor.shutdown()` (sweep and every room task stopped) and then closes the connection. What it
# does NOT do yet is broadcast `room_closed{server_shutdown}` to players still connected — the event
# type exists in protocol.py and nothing sends it. So a `docker stop` mid-round leaves clients on
# their own close handler ("Connection closed… reloading this page rejoins"), not a named reason. That
# is roadmap #L232's unfinished bullet, recorded in README rather than papered over here.
CMD ["python", "-m", "uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
