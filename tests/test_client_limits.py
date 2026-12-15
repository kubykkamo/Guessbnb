"""What the form promises, against what is enforced.

`maxlength` makes the browser refuse a 25th character silently, so a form capped below the API's limit
throws away input with no message. Raising `USERNAME_MAX` alone would do exactly that, and no other test
would notice.

Limits come from FastAPI's OpenAPI document and pydantic's JSON schema rather than being repeated here,
so moving one in `config.py` keeps these green and only markup left behind turns them red. The lookup is
a regex over one tag: there is no HTML parser in the dependencies.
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
    """No `minlength` fires here — the page clicks a button rather than submitting a form — so the
    placeholder is the only advance warning a short password gets. A placeholder saying 8 while
    `PASSWORD_MIN` says 12 is worse than saying nothing.
    """
    placeholder = re.search(r'placeholder="([^"]*)"', tag_of("password"))
    assert placeholder is not None, "the password input has no placeholder to warn with"
    assert str(config.PASSWORD_MIN) in placeholder.group(1)
