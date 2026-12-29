"""Regression cases for streamed type payloads. No desktop or API required."""
import pytest

from skydive_agent.actions.parser import LineActionParser, parse_action_line


@pytest.mark.parametrize("line, expected", [
    ('type "他说“你好”，别改‘引号’。"', '他说“你好”，别改‘引号’。'),
    ('type “今天读《雨》”', '今天读《雨》'),
    ("type It’s Monday", "It’s Monday"),
    (r'type "one\ntwo"', "one\ntwo"),
])
def test_preserve_text(line, expected):
    assert parse_action_line(line).args == {"text": expected}


@pytest.mark.parametrize("left,right", [('"', '"'), ("'", "'"), ("“", "”")])
def test_multiline_type_at_every_chunk_boundary(left, right):
    body = "第一行\n\nclick 10 20\n  末行"
    stream = f"type {left}{body}{right}\npress return\n"
    for split in range(len(stream) + 1):
        parser = LineActionParser()
        commands = parser.feed(stream[:split]) + parser.feed(stream[split:]) + parser.flush()
        assert [cmd.verb for cmd in commands] == ["type", "press"]
        assert commands[0].args["text"] == body


def test_escaped_quote_and_final_line_without_newline():
    parser = LineActionParser()
    assert not parser.feed('type "a' + '\\' + '"\n')
    assert not parser.feed('b"')
    assert [cmd.args for cmd in parser.flush()] == [{"text": 'a"\nb'}]


def test_unterminated_text_does_not_trigger_actions():
    parser = LineActionParser()
    assert not parser.feed('type "unfinished\nclick 50 50\n')
    assert not parser.flush()
    assert [cmd.verb for cmd in parser.feed("press return\n")] == ["press"]


def test_ordinary_command_before_multiline_text_is_dispatched_immediately():
    parser = LineActionParser()
    commands = parser.feed('click 1 2\r\ntype "first\r\n')
    assert [cmd.verb for cmd in commands] == ["click"]
    assert parser.feed('second"\r\n')[0].args == {"text": "first\nsecond"}
