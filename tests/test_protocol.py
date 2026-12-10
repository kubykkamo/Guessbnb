import json
import pytest
from pydantic import ValidationError

from src.game.protocol import (CmdJoinRoom, CmdSetSettings, EvtError, RoundEndedPayload,
                          decode_command)
import pprint



def test_garbage_input_results_in_error():

    input = "uidashuidhasui"

    output = decode_command(input)

    assert output.t == 'error'
    assert isinstance(output, EvtError)


def test_unknown_t_results_in_error():
    input = """
        {
            "t": "win_game",
            "seq": 2,
            "data": {
                "city": "Prague",
                "rounds": 4
            }
        }
        """


    output = decode_command(input)
    assert isinstance(output, EvtError)

def test_correct_payload_is_decoded():

    input = """
            {
                "t": "set_settings",
                "seq": 2,
                "data": {
                    "city": "Prague",
                    "rounds": 4
                }
            }
            """
    output = decode_command(input)

    assert isinstance(output, CmdSetSettings)
    assert output.t == "set_settings"
    assert output.data.city == "Prague"
    assert output.data.rounds == 4
    assert output.seq == 2


@pytest.mark.parametrize(
    "room_code, expected_error",
    [
        ("ABCDEF", None),                   # exactly ROOM_CODE_LENGTH
        ("ABCDEFG", "string_too_long"),     # one character too many
        ("ABCDEF ", "string_too_long"),     # pasted out of a message - the space counts
        ("AB1", "string_too_short"),        # too short
        ("abcdef", None),                   # passes: only the length is checked so far,
                                            # CODE_ALPHABET is not enforced on the wire yet
    ],
)
def test_room_code_must_be_exactly_six_characters(room_code, expected_error):
    """join_room/data/code is pinned to ROOM_CODE_LENGTH at both ends (#L37), which is why
    max_length matters as much as min_length: a code pasted from a chat line arrives with
    a space on the end. Today that is a rejection. If ws.py starts stripping the frame
    before decoding, this test is the record that it did not - and that decision belongs
    in DECISIONS.md, not in a loosened model.
    """
    frame = json.dumps({"t": "join_room", "seq": 1,
                        "data": {"code": room_code, "display_name": "Franta"}})

    output = decode_command(frame)

    if expected_error is None:
        assert isinstance(output, CmdJoinRoom)
        assert output.data.code == room_code
    else:
        assert isinstance(output, EvtError)
        # message is "<type> at <where>", so the failure names which field, not which code
        assert output.data.message == f"{expected_error} at join_room/data/code"


def test_round_ended_has_to_say_when_the_reveal_closes():
    """`deadline_ms` is required: a reveal frame that cannot say when it ends leaves the client
    counting down from `undefined`, which ticks forever reading NaN.
    """
    complete = {"actual_price": 1200.0, "results": [], "standings": [], "deadline_ms": 1_700_000_000_000}
    assert RoundEndedPayload(**complete).deadline_ms == complete["deadline_ms"]

    missing = dict(complete)
    missing.pop("deadline_ms")
    with pytest.raises(ValidationError):
        RoundEndedPayload(**missing)
