"""What the form promises, against what is actually enforced.

`index.html` puts `maxlength` on its inputs, and that is the browser refusing a 25th character of
username SILENTLY — no error, no message, the player's typing simply stops arriving. It is only a kind way
to behave for as long as the number agrees with the API. Change `USERNAME_MAX` to 32 and every form on the
page starts throwing away names the server would happily have taken, in a way no other test would notice,
because from the client's side nothing was ever rejected. So something has to compare the two. This is it.

The limits are read out of the published contract rather than repeated here: FastAPI's own OpenAPI
document for the REST body, pydantic's JSON schema for the wire. Nothing in this file knows that a
username is 24 characters long, which is the whole point — a limit can be moved in `config.py` and these
tests follow it, and only go red if the markup is left behind.

There is no HTML parser in the dependencies, correctly so for three inputs, so the lookup is a regex over
the one tag. It will not survive a reformatted page, and a failure naming the input it could not find is
an honest complaint in that case rather than a wrong answer.
"""

import re
from pathlib import Path

from src import config
from src.api.main import app
from src.game.protocol import CreateRoomPayload, JoinRoomPayload

INDEX = Path(__file__).resolve().parents[1] / "src" / "templates" / "index.html"


def tag_of(input_id: str) -> str:
    html = INDEX.read_text(encoding="utf-8")
    tag = re.search(rf'<input[^>]*id="{input_id}"[^>]*>', html, re.S)
    assert tag is not None, f'index.html has no <input id="{input_id}"> to check'
    return tag.group(0)


def declared(input_id: str) -> int:
    """The maxlength the browser was told, which is what it refuses to type past."""
    limit = re.search(r'maxlength="(\d+)"', tag_of(input_id))
    assert limit is not None, f'<input id="{input_id}"> declares no maxlength at all'
    return int(limit.group(1))


def enforced(properties: dict, field: str, key: str = "maxLength") -> int:
    limit = properties[field].get(key)
    assert limit is not None, f"{field} carries no {key}, so the form has nothing to agree with"
    return int(limit)


def credentials() -> dict:
    return app.openapi()["components"]["schemas"]["Credentials"]["properties"]


def test_the_account_inputs_declare_what_the_api_enforces():
    assert declared("username") == enforced(credentials(), "username")
    assert declared("password") == enforced(credentials(), "password")


def test_the_seat_name_input_declares_what_the_wire_enforces():
    """`#name` feeds `create_room`/`join_room`, not the account endpoint — another model, same rule."""
    wire = CreateRoomPayload.model_json_schema()["properties"]
    assert declared("name") == enforced(wire, "display_name")
    # And the two commands must agree with EACH OTHER: a name long enough to create a room with must not
    # be too long to join one with, or the room the form just made would be unjoinable from the same page.
    assert enforced(JoinRoomPayload.model_json_schema()["properties"], "display_name") \
        == enforced(wire, "display_name")


def test_the_password_hint_states_the_real_minimum():
    """No `minlength` fires here — the page never submits a `<form>`, it clicks a button — so the
    placeholder is the only advance warning a short password gets. It quotes a number from `config`, and
    a placeholder that says 8 while `PASSWORD_MIN` says 12 is worse than saying nothing.
    """
    placeholder = re.search(r'placeholder="([^"]*)"', tag_of("password"))
    assert placeholder is not None, "the password input has no placeholder to warn with"
    assert str(config.PASSWORD_MIN) in placeholder.group(1)
