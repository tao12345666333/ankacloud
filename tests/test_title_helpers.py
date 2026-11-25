"""Thread title helpers: what counts as a title, and how a reply is cleaned up."""

import pytest

from ankacloud.titles import (UNTITLED, clean_title, is_placeholder, seeded_title,
                              title_messages)


def test_placeholder_detection():
    assert is_placeholder("New thread")
    assert is_placeholder(" Untitled ")
    assert is_placeholder(None)
    assert not is_placeholder("Fix the login redirect")


@pytest.mark.parametrize("raw,expected", [    ('"Fix the login redirect."', "Fix the login redirect."),
    ("Title: 修复登录跳转\n", "修复登录跳转"),
    ("   ", ""),
    ("x" * 200, "x" * 60),
])
def test_clean_title(raw, expected):
    assert clean_title(raw) == expected


def test_title_messages_are_trimmed_to_the_message_and_answer_ends():
    messages = title_messages("x" * 5000, "y" * 5000)
    user = messages[1]["content"]
    assert "x" * 1000 in user and "x" * 1001 not in user
    assert "y" * 600 in user and "y" * 601 not in user
    assert "How the assistant answered" in user


def test_the_prompt_names_the_untitled_sentinel():
    """The model is told the exact string; the service matches on it."""
    system = title_messages("hi", "Hi! How can I help?")[0]["content"]
    assert UNTITLED in system
    assert "{untitled}" not in system  # the placeholder was filled in


def test_a_multiline_message_is_named_by_its_opening_line():
    """The rest of a message is detail; flattening it would cut a sentence."""
    assert seeded_title("fix the login redirect\n\nit loops on Safari\nsee #42") == "fix the login redirect"
    assert seeded_title("\n\n  Fix the flaky login redirect.  ") == "Fix the flaky login redirect."
