"""`GROUPSUM <code>` picks the digest's language; English when no code is given.

The code travels on the queue item, so a retried summariser run still writes in
the language that was asked for. An unknown code runs nothing -- opening every
group spends read receipts -- but it is answered, because a command that
produces nothing reads exactly like a dead daemon.
"""

from types import SimpleNamespace

import pytest

from wa_session.approval import groupsum_language, is_groupsum
from wa_session.config import Config
from wa_session.drafter import build_summary_prompt
from wa_session.pipeline import QueueItem, read_queue
from wa_session.tick import _collect_group_messages, _take_groupsum_request


# --- parsing ---------------------------------------------------------------

@pytest.mark.parametrize("text, code", [
    ("GROUPSUM", "ENG"),
    ("groupsum", "ENG"),
    ("GROUPSUM ENG", "ENG"),
    ("GROUPSUM rus", "RUS"),
    (" groupsum Heb. ", "HEB"),
    ("GROUPSUM FR", "FR"),
])
def test_the_language_code_is_read_from_the_command(text, code):
    assert groupsum_language(text) == code


@pytest.mark.parametrize("text", [
    "GROUPSUM later maybe", "ok groupsum", "GROUPSUM RUS please", "GROUP SUM",
    "GROUPSUM R2", "",
])
def test_anything_longer_is_still_not_a_command(text):
    assert groupsum_language(text) is None
    assert is_groupsum(text) is False


# --- the prompt ------------------------------------------------------------

def prompt(code=None):
    chats = [{"chat": "G", "messages": []}]
    if code is None:
        return build_summary_prompt(chats, "sum-1")
    return build_summary_prompt(chats, "sum-1", code)


def test_the_default_is_english():
    assert prompt() == prompt("ENG")
    assert "whole digest in ENGLISH" in prompt()


def test_russian_is_asked_for_and_hebrew_may_still_be_quoted():
    text = prompt("RUS")
    assert "whole digest in RUSSIAN" in text
    assert "digest text in Russian" in text
    assert "Quote the original Hebrew ONLY where" in text
    assert "ENGLISH" not in text


def test_hebrew_summarises_rather_than_copies():
    text = prompt("HEB")
    assert "whole digest in HEBREW" in text
    assert "digest text in Hebrew" in text
    assert "do not copy messages word for word" in text
    assert "ENGLISH" not in text


@pytest.mark.parametrize("code", ["ENG", "RUS", "HEB"])
def test_every_language_keeps_the_other_rules(code):
    text = prompt(code)
    assert "do not mix languages" in text
    assert "Chat names stay as they are written" in text
    assert "REPORT, DO NOT INFER" in text


# --- the queue item --------------------------------------------------------

def test_an_item_queued_before_this_change_reads_as_english():
    item = QueueItem.from_dict({"queue_id": "sum-1", "chat": "__summary__"})
    assert item.language == "ENG"


def test_the_language_survives_the_round_trip():
    item = QueueItem(queue_id="sum-1", chat="__summary__", language="HEB")
    assert QueueItem.from_dict(item.as_dict()).language == "HEB"


# --- the tick --------------------------------------------------------------

@pytest.fixture
def config(tmp_path) -> Config:
    (tmp_path / "p").mkdir()
    cfg = Config(profile_dir=tmp_path / "p" / ".wa-profile",
                 state_dir=tmp_path / "p" / ".wa-state", rotate_after_hours=24.0)
    agent = tmp_path / "p" / ".wa-agent"
    agent.mkdir(parents=True, exist_ok=True)
    (agent / "allowlist.json").write_text(
        '[{"name": "G1", "is_group": true, "mode": "summarize"}]', encoding="utf-8")
    return cfg


@pytest.fixture
def selfchat(monkeypatch):
    """A self-chat holding one command, and a record of the notes posted."""
    state = {"text": "", "notes": []}

    def fake_read(page, limit=25, **kw):
        return [SimpleNamespace(msg_id="m1", text=state["text"])]

    monkeypatch.setattr("wa_session.selfchat.read", fake_read)
    monkeypatch.setattr("wa_session.tick.post_note",
                        lambda page, text, **kw: state["notes"].append(text) or "id")
    return state


def test_the_requested_language_is_returned(config, selfchat):
    selfchat["text"] = "GROUPSUM RUS"
    result = {"actions": []}
    assert _take_groupsum_request(None, config, result) == "RUS"
    assert {"groupsum": "requested", "language": "RUS"} in result["actions"]
    assert selfchat["notes"] == []


def test_an_unknown_code_runs_nothing_but_says_so(config, selfchat):
    selfchat["text"] = "GROUPSUM FR"
    result = {"actions": []}
    assert _take_groupsum_request(None, config, result) is None
    assert len(selfchat["notes"]) == 1
    assert '"FR"' in selfchat["notes"][0]
    assert "GROUPSUM RUS" in selfchat["notes"][0]


def test_an_unknown_code_is_answered_once(config, selfchat):
    selfchat["text"] = "GROUPSUM FR"
    _take_groupsum_request(None, config, {"actions": []})
    _take_groupsum_request(None, config, {"actions": []})
    assert len(selfchat["notes"]) == 1


def test_the_queued_digest_carries_the_language(config, monkeypatch):
    monkeypatch.setattr("wa_session.tick.read_chat", lambda page, name, depth=10:
                        {"ok": True, "messages": [{"msg_id": "a", "text": "a"}]})
    monkeypatch.setattr("wa_session.tick.list_unread", lambda page: [])
    _collect_group_messages(None, config, {"actions": []}, "HEB")
    [item] = read_queue(config)
    assert item.language == "HEB"
