"""Control bot command and button parsing (no Telegram)."""
from __future__ import annotations

import pytest

from copybot.control import Command, parse_button, parse_command


@pytest.mark.parametrize("text,expected", [
    ("/pos", Command("pos")),
    ("/start", Command("help")),
    ("/close NVDA", Command("close", "NVDA", 100.0, False)),
    ("/close nvda 50%", Command("close", "NVDA", 50.0, False)),
    ("/close@MyCopyBot $ant now 25", Command("close", "ANT", 25.0, True)),
    ("/close all now", Command("close", "ALL", 100.0, True)),
])
def test_parse_command(text, expected):
    assert parse_command(text) == expected


@pytest.mark.parametrize("text,fragment", [
    ("/close", "Which position?"), ("/close NVDA 150%", "Didn't understand"), ("/buy NVDA", "Unknown command"),
    ("close NVDA", "start with /"),
])
def test_parse_command_errors(text, fragment):
    assert fragment in parse_command(text)


def test_parse_button():
    assert parse_button("c|NVDA-USD|50|p|1796224194") == ("close", "NVDA-USD", 50.0, False, 1796224194)
    assert parse_button("c|ANTHROPIC-USD|100|n|1") == ("close", "ANTHROPIC-USD", 100.0, True, 1)
    assert parse_button("ca|n") == ("close_all", True)
    assert parse_button("x") == ("cancel",)
    assert parse_button("c|NVDA-USD|abc|p|1") is None and parse_button("junk") is None
