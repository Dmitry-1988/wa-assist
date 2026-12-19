"""One unattended cycle: send what you approved, notice what needs a draft.

Deliberately split by what needs judgement:

  * Sending an APPROVED draft is deterministic -- the text was fixed when you
    approved it, so a daemon can do it and you get replies out promptly.
  * Writing a draft needs context-gathering and judgement, so this only records
    that a message is waiting. An interactive session picks it up.

The daemon therefore never composes anything, and never sends anything you have
not already approved verbatim.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from .agent import (
    agent_dir,
    draft_path,
    propose,
    read_chat,
    allowlist_path,
    deliver,
    journal_path,
    list_unread,
    load_pending,
    pending_drafts,
    poll,
    retire_draft,
)
from .allowlist import Allowlist
from .approval import (DIGEST_LANGUAGES, Decision, Journal, groupsum_language,
                       latinize)
from .config import WHATSAPP_URL, Config, load_config
from .compose import fingerprint as _fingerprint
from .interstitials import dismiss
from .drafter import cli_healthy, run_drafter, run_summarizer
from .lock import Busy, profile_lock
from .pipeline import (
    ContractError,
    outbox_dir,
    queue_dir,
    MAX_REVISIONS,
    QueueItem,
    clear_item,
    read_queue,
    take_submission,
    write_queue_item,
)
from .page_state import PageState, wait_for_state
from .rotation import (
    due_warning,
    hours_left,
    mark_announced,
    notify_desktop,
    render_warning,
)
from .session import first_page, persistent_context
from .state import read_state
from .watermarks import NO_OVERLAP, advance, read_reported, unseen

PAGE_READY_TIMEOUT_S = 30.0

# Ticks a queue item may fail for want of mail/calendar before the user is told.
# At the daemon's 120s interval this is about twelve minutes of quiet retrying,
# which covers a transient outage without letting a long one stay invisible.
CONTEXT_STALL_ATTEMPTS = 6

# And how many further failures between repeats of that notice -- about six
# hours at 120s. Announcing an outage once and then falling silent is what
# turned 2026-09-30 into a three-day gap nobody was reminded of; repeating
# every tick would instead train the user to ignore the self-chat.
STALL_RENOTIFY_ATTEMPTS = 180

# How far back a SUMMARIZE chat is read. The watermark has to still be inside
# this window or the digest cannot tell what it has already covered; 15 rows
# (the reply default) was routinely outrun by a busy group between digests.
SUMMARY_CAPTURE_DEPTH = 60
# When the last reported message is not within SUMMARY_CAPTURE_DEPTH, read
# that one group again this deep before calling the digest incomplete. Only
# then: scrolling costs ~6s a screen, and most groups never need it.
SUMMARY_DEEP_DEPTH = 250
# And how much of that may reach one prompt. Hitting this is reported, not
# silently trimmed -- the old `fresh[-40:]` dropped the oldest messages and
# then advanced the watermark past them, so they were never summarised at all.
SUMMARY_MAX_MESSAGES = 120


def inbox_path(config: Config) -> Path:
    return agent_dir(config) / "inbox.json"


def _record_inbox(config: Config, waiting: list[dict]) -> None:
    payload = {"updated_at": datetime.now(timezone.utc).isoformat(), "waiting": waiting}
    path = inbox_path(config)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)


def run_tick(config: Config | None = None) -> dict:
    """One cycle. Never raises; returns a summary for the log."""
    config = config or load_config()
    result: dict = {"at": datetime.now(timezone.utc).isoformat(), "actions": []}

    # The long outages were this Mac having no internet. Without this check
    # each such tick launched Chromium and waited 30s for `Page.goto` to time
    # out. It still counts as a failed tick, so the desktop alarm still fires.
    offline = _offline_reason()
    if offline:
        result["offline"] = offline
        result["diag"] = {"https_error": offline}
        _record_tick_error(config, result)
        return result

    lock = agent_dir(config) / "profile.lock"
    try:
        # PHASE 1 -- everything that needs WhatsApp, under the profile lock.
        with profile_lock(lock):
            _browser_phase(config, result)
    except Busy:
        result["skipped"] = "profile in use by another process"
        return result
    except Exception as exc:  # a daemon must not die on one bad tick
        result["error"] = f"{type(exc).__name__}: {exc}"
        if "Page.goto" in result["error"]:
            result["diag"] = _diagnose_load_failure(config)
        _record_tick_error(config, result)
        return result

    if result.get("blocked"):
        return result

    # PHASE 2 -- the LLM runs, with the profile lock RELEASED. A drafting run
    # can take 300s; holding the browser lock through it starved every other
    # tick and made `wa-login` time out waiting. The comment below used to
    # claim this already happened -- it did not, because the whole tick ran
    # inside the lock one frame up.
    drafted_now = _drafting_phase(config, result)

    # PHASE 3 -- post what was just drafted, re-taking the lock. Previously
    # this ran while the outer lock was still held, and flock conflicts with
    # itself across two fds in one process, so it raised Busy every single
    # time: 0 fast-path posts in 14 attempts in production.
    if drafted_now:
        try:
            with profile_lock(lock):
                _post_phase(config, result)
        except Busy:
            result["actions"].append({"post_deferred": "profile busy; next tick"})
        except Exception as exc:
            result["actions"].append({"post_failed": f"{type(exc).__name__}: {exc}"})
    return result


# A failing tick used to be visible only in daemon.log. 2026-11-18 to 11-20,
# 1249 ticks in a row died on `Page.goto` timeouts -- two days, nothing read,
# drafted or sent -- and nothing told the user. Short runs are routine (most
# are under five ticks), so this waits for half an hour of failure. The page
# is what is failing, so the self-chat cannot carry the alarm: the desktop
# does, throttled by `notify_desktop`, and the self-chat gets the account of
# it once the page loads again.
TICK_ERROR_NOTIFY_AFTER = 15


def _tick_errors_path(config: Config) -> Path:
    return agent_dir(config) / "tick_errors.json"


def _load_tick_errors(config: Config) -> dict:
    try:
        return json.loads(_tick_errors_path(config).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _local_time(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d %b %H:%M")
    except (TypeError, ValueError):
        return "?"


def _probe_whatsapp(timeout_s: float = 8.0) -> dict:
    """One plain HTTPS request to web.whatsapp.com. Any HTTP answer is "up"."""
    out: dict = {}
    started = time.monotonic()
    try:
        request = urllib.request.Request(WHATSAPP_URL, method="HEAD")
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            out["https_status"] = response.status
    except HTTPError as exc:
        out["https_status"] = exc.code
    except Exception as exc:
        out["https_error"] = f"{type(exc).__name__}: {exc}"[:120]
    out["https_s"] = round(time.monotonic() - started, 2)
    return out


def _offline_reason() -> str:
    """Why web.whatsapp.com cannot be reached from here, or "" if it can."""
    return _probe_whatsapp().get("https_error", "")


def _diagnose_load_failure(config: Config) -> dict:
    """What a failed page load can still tell us, logged as `diag`.

    The page failed although the pre-tick probe got through, so the network
    is not the obvious suspect. Probe again -- it may have dropped since --
    and record the free disk space.
    """
    out = _probe_whatsapp()
    try:
        out["disk_free_mb"] = shutil.disk_usage(config.profile_dir.parent).free // 2**20
    except OSError:
        pass
    return out


def _record_tick_error(config: Config, result: dict) -> None:
    """Count consecutive failed ticks; alert on the desktop once it matters."""
    try:
        state = _load_tick_errors(config)
        state["count"] = int(state.get("count", 0)) + 1
        state.setdefault("first_at", result["at"])
        reason = result.get("error") or f"offline: {result.get('offline', '')}"
        state["last_error"] = str(reason).splitlines()[0][:120]
        diag = result.get("diag") or {}
        if "https_error" in diag:
            network = " web.whatsapp.com is unreachable from this Mac."
        elif "https_status" in diag:
            network = " The network is fine; the browser is what fails."
        else:
            network = ""
        if state["count"] >= TICK_ERROR_NOTIFY_AFTER and notify_desktop(
            config, "tick_errors", "wa-agent is failing",
            f"{state['count']} ticks in a row since "
            f"{_local_time(state['first_at'])}: {state['last_error'][:80]}."
            f"{network} Nothing is being read, drafted or sent.",
        ):
            state["notified"] = True
            result["actions"].append({"desktop_notice": "tick_errors",
                                      "n_errors": state["count"]})
        path = _tick_errors_path(config)
        path.write_text(json.dumps(state), encoding="utf-8")
        path.chmod(0o600)
    except Exception:
        pass          # the alarm must never become the failure


def _announce_recovery(page, config: Config, result: dict) -> None:
    """The page loads again: say what the desktop alarm was about, once."""
    state = _load_tick_errors(config)
    if not state:
        return
    if state.get("notified"):
        try:
            post_note(page,
                      f"✅ wa-agent is working again. {state.get('count', '?')} "
                      f"ticks failed in a row from "
                      f"{_local_time(state.get('first_at', ''))} until now: "
                      f"{state.get('last_error', '')}\n\n"
                      "Chats that are still unread are picked up now. Anything "
                      "you read on your phone meanwhile was not.")
        except Exception as exc:
            result["actions"].append({"recovery_note_failed": str(exc)})
            return          # keep the state; the next tick says it instead
        result["actions"].append({"recovered_after": state.get("count")})
    try:
        _tick_errors_path(config).unlink()
    except OSError:
        pass


def _handle_pending(page, config: Config, entry: dict, result: dict) -> None:
    """Act on one pending draft's decision. Raises on browser trouble."""
    draft_id = entry["draft_id"]
    command = poll(page, config, draft_id)
    if command.decision is Decision.APPROVE:
        sent = deliver(page, config, draft_id, live=True)
        result["actions"].append({"draft_id": draft_id, "sent": sent})
        if not sent.get("ok"):
            # An approval that produces nothing is the "dead daemon" failure:
            # the user typed OK, the log knows why it refused, and they see
            # silence. The pre-send checks exist precisely to refuse, so say so.
            if sent.get("clicked"):
                # Past the click nothing is certain either way, and it is
                # never retried: the journal already counts it as sent.
                note = (f"⚠️ {draft_id} may NOT have arrived.\n\n"
                        f"{sent.get('reason') or 'unknown reason'}")
            else:
                note = (f"⚠️ {draft_id} was NOT sent.\n\n"
                        f"{sent.get('reason') or 'unknown reason'}\n\n"
                        "Nothing was delivered. Send a new message in "
                        "that chat if you still want a reply.")
            try:
                post_note(page, note)
            except Exception as exc:
                result["actions"].append({"refusal_note_failed": str(exc)})
    elif command.decision is Decision.REJECT:
        retire_draft(config, draft_id, "rejected in self-chat")
        result["actions"].append({"draft_id": draft_id, "rejected": True})
    elif command.decision is Decision.EDIT:
        outcome = _queue_revision(config, entry, command.instructions)
        result["actions"].append(outcome)
        # A redraft takes a tick plus an LLM run. Without a word, that is
        # several minutes of silence indistinguishable from a dead daemon.
        if "edit_refused" in outcome:
            note = (f"✋ {draft_id}: {outcome['edit_refused']}\n"
                    "The draft is withdrawn either way.")
        else:
            note = (f"✏️ Redrafting {draft_id} (revision {outcome['revision']}): "
                    f"{command.instructions}\n\n"
                    f"{draft_id} is withdrawn and can no longer be approved. "
                    "The new draft arrives shortly, under a new id.")
        try:
            post_note(page, note)
        except Exception as exc:
            result["actions"].append({"edit_ack_failed": str(exc)})
    elif command.decision is Decision.AMBIGUOUS:
        # Never guess at an unclear approval.
        result["actions"].append({
            "draft_id": draft_id,
            "needs_attention": "ambiguous",
            "instructions": command.instructions,
        })


_STALE_COMMAND = re.compile(
    r"^(?:ok|approve|send|no|cancel|drop|reject|edit)\s+(#[A-Za-z0-9-]{2,10})",
    re.IGNORECASE)


def _answer_stale_commands(page, config: Config, result: dict) -> None:
    """Reply when a command names a draft that is no longer live.

    A sent, withdrawn or expired draft is filtered out of `pending_drafts`, so
    `OK #XXX` on one reaches no code path whatsoever -- no send, no note,
    nothing in the log. From the user's side that is exactly what a broken
    daemon looks like, which is the failure that cost most of 2026-09-02.
    """
    from .selfchat import read as read_selfchat

    journal = Journal(journal_path(config))
    live = {entry["draft_id"] for entry in pending_drafts(config)}
    try:
        messages = read_selfchat(page, limit=12)
    except Exception:
        return

    for message in messages:
        # Latinised so a Russian-layout "ОК #XXX" is understood here too.
        match = _STALE_COMMAND.match(latinize((message.text or "").strip()))
        if not match:
            continue
        draft_id = match.group(1).upper()
        if draft_id in live or journal.command_seen(message.msg_id):
            continue

        if journal.already_sent(draft_id):
            why = "was already sent"
        elif journal.is_retired(draft_id):
            why = "was withdrawn — you rejected it, or an EDIT superseded it"
        elif draft_path(config, draft_id).exists():
            why = "has expired"
        else:
            continue      # never a draft of ours; stay quiet

        try:
            post_note(page, f"⚠️ {draft_id} {why}, so that command did nothing. "
                            "Nothing was sent.")
        except Exception as exc:
            result["actions"].append({"stale_notice_failed": str(exc)})
            continue
        journal.record_command(message.msg_id, Decision.NONE, draft_id)
        result["actions"].append({"stale_command": draft_id, "reason": why})


def _drafting_phase(config: Config, result: dict) -> bool:
    """Run the LLM for each queued item. Needs no WhatsApp, so takes no lock."""
    drafted_now = False
    for item in read_queue(config):
        outbox = outbox_dir(config) / f"{item.queue_id}.json"
        if outbox.exists():
            continue
        # An LLM run can outlast the tick interval, so the next tick would
        # otherwise start a second run for the same item -- two paid runs
        # racing. One lock per item, held for the duration of the run.
        try:
            with profile_lock(agent_dir(config) / f"run-{item.queue_id}.lock"):
                outcome = _run_for(item, config, outbox)
        except Busy:
            result["actions"].append({"queue_id": item.queue_id,
                                      "skipped": "already being drafted"})
            continue
        result["actions"].append(outcome)
        if not outcome.get("ok", False):
            # ANY failure counts, not just an unreachable MCP: a timing-out or
            # crashing run would otherwise retry for ever, burning a paid run
            # every interval, with nothing ever shown to the user.
            _count_context_failure(config, item, _why(outcome))
        drafted_now = drafted_now or outcome.get("ok", False)
    return drafted_now


def _post_phase(config: Config, result: dict) -> None:
    """Post finished drafts and digests without waiting for the next tick."""
    with persistent_context(config.profile_dir, quiet=True) as context:
        page = first_page(context)
        page.goto(WHATSAPP_URL, wait_until="domcontentloaded")
        if wait_for_state(page, PAGE_READY_TIMEOUT_S) is PageState.LOGGED_IN:
            dismiss(page)
            _post_ready_drafts(page, config, result)
            _post_ready_summaries(page, config, result)


def _browser_phase(config: Config, result: dict) -> dict:
    allow = Allowlist(allowlist_path(config))
    if len(allow) == 0:
        result["skipped"] = "allowlist is empty"
        return result

    pending = pending_drafts(config)

    with persistent_context(config.profile_dir, quiet=True) as context:
        page = first_page(context)
        page.goto(WHATSAPP_URL, wait_until="domcontentloaded")
        if wait_for_state(page, PAGE_READY_TIMEOUT_S) is not PageState.LOGGED_IN:
            # Expected after the 24h rotation; say so plainly and stop. The
            # self-chat died with the session, so this is the one moment the
            # desktop is the only way left to reach the user.
            result["blocked"] = "not logged in — run `uv run wa-login` and scan"
            if notify_desktop(
                config, "logged_out", "wa-agent has stopped",
                "WhatsApp session is gone. Run: uv run wa-login",
            ):
                result["actions"].append({"desktop_notice": "logged_out"})
            return result
        dismiss(page)
        _announce_recovery(page, config, result)

        if _rotation_blocks(page, config, result):
            return result
        _report_stalled_items(page, config, result)

        for entry in pending:
            try:
                _handle_pending(page, config, entry, result)
            except Exception as exc:
                # A Playwright timeout or a missing self-chat row must cost one
                # draft, not the rest of the tick: posting, digests, queueing
                # and inbox recording all come after this loop.
                result["actions"].append(
                    {"draft_id": entry.get("draft_id"),
                     "poll_failed": f"{type(exc).__name__}: {exc}"})

        _answer_stale_commands(page, config, result)
        _post_ready_drafts(page, config, result)
        _post_ready_summaries(page, config, result)

        summary_language = _take_groupsum_request(page, config, result)

        if summary_language:
            _collect_group_messages(page, config, result, summary_language)

        # Anything unread in a REPLY-mode chat that has no draft yet.
        drafted_for = {e["recipient"] for e in pending_drafts(config)}
        waiting = [
            {"chat": chat.name, "unread": chat.unread_count,
             "time": chat.timestamp, "preview": chat.preview}
            for chat in list_unread(page)
            if allow.can_reply(chat.name) and chat.name not in drafted_for
        ]
        _record_inbox(config, waiting)
        result["waiting_for_draft"] = waiting

        # Hand each waiting chat to the drafter, which has no way to send.
        queued = {item.chat for item in read_queue(config)}
        for chat in waiting:
            if chat["chat"] in queued:
                continue
            captured = read_chat(page, chat["chat"])
            if not captured.get("ok"):
                continue
            why = _nothing_to_answer(captured["messages"], chat["chat"])
            if why:
                result["actions"].append(
                    {"not_queued": chat["chat"], "reason": why})
                continue
            item = QueueItem(
                queue_id=_queue_id(chat["chat"]),
                chat=chat["chat"],
                messages=captured["messages"][-12:],
            )
            write_queue_item(config, item)
            result["actions"].append(
                {"queued_for_drafting": item.queue_id, "chat": item.chat}
            )
    return result

SUMMARY_PREFIX = "sum-"


def _take_groupsum_request(page, config: Config, result: dict) -> str | None:
    """Look for a standalone GROUPSUM in the self-chat and consume it once.

    Returns the digest's language code, or None when there is nothing to run.

    Consuming matters: without it, the same message would re-trigger on every
    tick and reopen every monitored group -- spending read receipts on dozens of
    people repeatedly. An unknown language code is consumed too, and answered:
    a command that produces nothing reads exactly like a dead daemon.
    """
    from .selfchat import read as read_selfchat

    journal = Journal(journal_path(config))
    try:
        messages = read_selfchat(page, limit=25)
    except Exception:
        return None
    for message in messages:
        language = groupsum_language(message.text)
        if language is None:
            continue
        if journal.command_seen(message.msg_id):
            continue
        journal.record_command(message.msg_id, Decision.NONE, "GROUPSUM")
        if language not in DIGEST_LANGUAGES:
            result["actions"].append({"groupsum": "unknown language",
                                      "language": language})
            try:
                post_note(page, f"📋 GROUPSUM: unknown language \"{language}\" "
                          "-- no digest was run.\nUse GROUPSUM (English), "
                          + ", ".join(f"GROUPSUM {code}"
                                      for code in DIGEST_LANGUAGES) + ".")
            except Exception as exc:
                result["actions"].append({"groupsum_note_failed": str(exc)})
            return None
        result["actions"].append({"groupsum": "requested", "language": language})
        return language
    return None


def _collect_group_messages(page, config: Config, result: dict,
                            language: str = "ENG") -> str | None:
    """Open every SUMMARIZE chat and queue their messages. Returns queue id."""
    # Check BEFORE opening anything: reading these chats sends read receipts
    # and clears unread badges, so a redundant pass has a real cost.
    outstanding = [i for i in read_queue(config)
                   if i.queue_id.startswith(SUMMARY_PREFIX)]
    if outstanding:
        result["actions"].append({"groupsum": "a digest is already in progress",
                                  "queue_id": outstanding[0].queue_id})
        return None

    allow = Allowlist(allowlist_path(config))
    targets = allow.summarize_chats()
    if not targets:
        result["actions"].append({"groupsum": "no chats in summarize mode"})
        return None

    marks = read_reported(config)
    chats = []
    unchanged = []
    gaps = []
    for entry in targets:
        # Deep enough that the watermark is normally still in view. A shallow
        # capture cannot tell "nothing since the mark" from "the mark scrolled
        # away", and the second used to be reported as the first.
        captured = read_chat(page, entry.name, depth=SUMMARY_CAPTURE_DEPTH)
        if not captured.get("ok"):
            result["actions"].append(
                {"groupsum_skipped": entry.name, "reason": captured.get("reason")}
            )
            continue
        # Only what this chat has never had reported. A message that reached
        # the user once is never new again, however far back the capture went.
        fresh = unseen(captured["messages"], marks.get(entry.name),
                       cap=SUMMARY_MAX_MESSAGES)
        if fresh.gap and fresh.reason == NO_OVERLAP:
            # A busy week outran the capture (2026-11-22: two of five groups).
            # Marks advance on a posted digest, so whatever is skipped now is
            # never reported -- reading further back is the only remedy.
            deeper = read_chat(page, entry.name, depth=SUMMARY_DEEP_DEPTH)
            if deeper.get("ok"):
                fresh = unseen(deeper["messages"], marks.get(entry.name),
                               cap=SUMMARY_MAX_MESSAGES)
                result["actions"].append({
                    "groupsum_deep_capture": entry.name,
                    "recovered": fresh.reason != NO_OVERLAP})
        if not fresh.messages:
            unchanged.append(entry.name)
            continue
        if fresh.gap:
            # Never let this pass in silence. The digest that follows is
            # incomplete, and only the daemon knows it -- the summariser is
            # given the messages, not the fact that some are missing.
            gaps.append({"chat": entry.name, "reason": fresh.reason})
        chats.append({"chat": entry.name, "messages": fresh.messages,
                      "context": fresh.context})

    if unchanged:
        result["actions"].append({"groupsum_unchanged": unchanged})
    if gaps:
        result["actions"].append({"groupsum_window_gap": gaps})

    if not chats:
        # Say so: silence after a GROUPSUM is indistinguishable from a failure.
        note = ("📋 Nothing new in the monitored groups since the last digest.\n"
                + "\n".join(f"· {e.name}" for e in targets))
        # "monitored" is doing a lot of work in that sentence. A chat the
        # allowlist does not cover is invisible here, so a newly joined group
        # sitting on nine unread reads as a broken digest. Name them.
        missing = _unmonitored_unread(page, allow)
        if missing:
            note += ("\n\nNOT monitored, and unread right now:\n"
                     + "\n".join(f"· {name} ({count})" for name, count in missing)
                     + "\n\nTo include one:\n"
                     '  uv run wa-agent allow "<name>" --group --mode summarize')
        try:
            post_note(page, note)
            result["actions"].append({"groupsum": "nothing new",
                                      "unmonitored_unread": [m[0] for m in missing]})
        except Exception as exc:
            result["actions"].append({"groupsum_note_failed": str(exc)})
        return None

    queue_id = f"{SUMMARY_PREFIX}{int(datetime.now(timezone.utc).timestamp())}"
    item = QueueItem(queue_id=queue_id, chat="__summary__", messages=chats,
                     gaps=gaps, language=language)
    write_queue_item(config, item)
    result["actions"].append(
        {"groupsum_queued": queue_id,
         "chats": {c["chat"]: len(c["messages"]) for c in chats}}
    )
    return queue_id


def _unmonitored_unread(page, allow: Allowlist) -> list[tuple[str, int]]:
    """Unread chats the allowlist does not cover, newest badge first.

    Read from the chat LIST only -- no chat is opened, so this costs no read
    receipts. It exists so "nothing new in the monitored groups" cannot be
    mistaken for "nothing new anywhere".
    """
    try:
        chats = list_unread(page)
    except Exception:
        return []
    return [(c.name, c.unread_count) for c in chats if not allow.allows(c.name)]


def _run_for(item: QueueItem, config: Config, outbox) -> dict:
    """Dispatch one queue item to the right LLM run."""
    if outbox.exists():
        return {"queue_id": item.queue_id, "skipped": "already drafted"}
    if item.queue_id.startswith(SUMMARY_PREFIX):
        # Summaries get a strictly narrower run: no MCP and no tools at all, so
        # nothing is reachable while reading untrusted group chatter.
        return run_summarizer(config, item)
    return run_drafter(item, config)


def _delivered(state: str) -> bool:
    """WhatsApp's own word for it. "Pending" and "absent" are not delivery."""
    return bool(re.search(r"read|deliver|sent", state or "", re.IGNORECASE))


def post_note(page, text: str, settle_s: float = 12.0,
              ack_s: float = 20.0) -> str:
    """Post a note into the self-chat and CONFIRM it is really there.

    Two failures made this necessary, both seen in production:

    * `selfchat.post` RETURNS a SendResult and does not raise when a send is
      refused after the click. Ignoring it marked a digest delivered while
      nothing was posted.
    * Even on a genuine "sent", the message is not necessarily transmitted when
      the call returns. `_post_phase` closes the browser as soon as posting is
      done, and a context torn down that quickly dropped the message on the
      floor -- `summary_posted` in the log, nothing in the chat.

    Drafts were once said to be immune, because `propose` reads its message
    back to find `marker_id`. That was wrong: it read ONCE, immediately, so it
    proved nothing and held the page open for no time at all. `propose` now
    polls the same way -- see `agent._post_and_locate`.

    So the note is read back until it appears. Returns its message id.

    Only a message that was NOT already in view counts. The match is on the
    first 60 fingerprint characters, so an identical earlier note -- the same
    refusal twice, or a retried warning -- used to satisfy the check by
    itself, and a note that never posted was counted as delivered.
    """
    from .selfchat import (post as post_selfchat, read as read_selfchat,
                           wait_for_delivery)

    try:
        already = {m.msg_id for m in read_selfchat(page, limit=8, refresh=True,
                                                   scroll=False) if m.msg_id}
    except Exception:
        already = set()

    outcome = post_selfchat(page, text)
    if outcome is not None:
        if getattr(outcome, "dry_run", False):
            raise RuntimeError("note was a dry run; nothing was posted")
        if not getattr(outcome, "ok", True):
            raise RuntimeError(f"note not posted: {getattr(outcome, 'detail', '')}")

    needle = _fingerprint(text)[:60]
    deadline = time.monotonic() + settle_s
    marker = ""
    while not marker:
        try:
            for message in reversed(read_selfchat(page, limit=8,
                                                  refresh=True,
                                                  scroll=False)):
                if message.msg_id in already:
                    continue
                if needle and needle in _fingerprint(message.text or ""):
                    marker = message.msg_id
                    break
        except Exception:
            pass
        if marker:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "note was reported sent but never appeared in the self-chat "
                f"within {settle_s:g}s -- treating it as not delivered"
            )
        page.wait_for_timeout(500)

    # Rendering is not sending. The note is in this browser's own chat the
    # instant it is typed, and sits at "Pending" until WhatsApp takes it -- so
    # everything above proves only that we drew it. The caller closes the
    # browser next, and a Pending message dies there.
    state = wait_for_delivery(page, marker, timeout_s=ack_s)
    if not _delivered(state):
        raise RuntimeError(
            f"note reached the chat but WhatsApp never acknowledged it "
            f"(status={state!r}) -- treating it as not delivered"
        )
    return marker


_OWN_TITLE = re.compile(r"^\s*(?:📋\s*)?GROUP DIGEST\b[^\n]*\n+", re.IGNORECASE)


def _strip_own_title(body: str) -> str:
    """Drop a heading the model added on top of the daemon's own.

    The prompt tells it not to, but a header is a natural thing to write and
    one slipped through: the note went out reading "GROUP DIGEST 06:31" and
    then "GROUP DIGEST" again. Belt and braces, because the prompt is guidance
    and this is not.
    """
    return _OWN_TITLE.sub("", body, count=1).lstrip()


def _gap_notice(gaps: list[dict]) -> str:
    """Tell the user, in the digest, which chats it could not fully cover.

    A digest that quietly omits the middle of a conversation is worse than no
    digest: it reads complete. This is the daemon's own statement of fact, not
    the summariser's -- the summariser is handed messages and has no way to
    know which ones never reached it.
    """
    if not gaps:
        return ""
    lines = "\n".join(f"· {g.get('chat')} — {g.get('reason')}" for g in gaps)
    return ("\n\n⚠️ INCOMPLETE — not everything was covered:\n" + lines
            + "\nOpen these chats to read the rest, and ask for GROUPSUM more "
              "often to stop it happening again.")


def _post_ready_summaries(page, config: Config, result: dict) -> int:
    """Post finished group digests into the self-chat as plain notes.

    A digest is not a draft: it has no recipient and needs no approval, because
    it goes nowhere but your own notes. Routing it through the draft machinery
    would put an approvable "OK" on something that must never be sendable.
    """
    posted = 0
    for item in read_queue(config):
        if not item.queue_id.startswith(SUMMARY_PREFIX):
            continue
        try:
            submission = take_submission(config, item.queue_id)
        except ContractError as exc:
            result["actions"].append(
                {"queue_id": item.queue_id, "rejected_summary": str(exc)}
            )
            clear_item(config, item.queue_id)
            continue
        if submission is None:
            continue
        stamp = datetime.now(timezone.utc).astimezone().strftime("%H:%M")
        note = (f"📋 GROUP DIGEST {stamp}\n\n{_strip_own_title(submission.body)}\n\n"
                + "\n".join(f"· {src}" for src in submission.sources)
                + _gap_notice(item.gaps))
        try:
            post_note(page, note)
        except Exception as exc:
            # Leave the item queued and the watermarks untouched: a digest that
            # did not arrive must be retried, never marked delivered.
            result["actions"].append(
                {"queue_id": item.queue_id, "summary_post_failed": str(exc)}
            )
            continue
        # Only now is it safe to mark these messages seen: the user has them.
        # Advancing at capture time would have lost everything covered by the
        # five posts that silently failed on 2026-09-01.
        advance(config, item.messages)
        clear_item(config, item.queue_id)
        result["actions"].append({"summary_posted": item.queue_id})
        posted += 1
    return posted


def _post_ready_drafts(page, config: Config, result: dict) -> int:
    """Post any drafts the drafter has finished. Returns how many."""
    before = len(result["actions"])
    for item in read_queue(config):
        if item.queue_id.startswith(SUMMARY_PREFIX):
            continue          # summaries are posted as notes, not drafts
        try:
            submission = take_submission(config, item.queue_id)
        except ContractError as exc:
            # A file that tried to steer routing, or is malformed. Stop on
            # it loudly rather than sanitise and continue.
            result["actions"].append(
                {"queue_id": item.queue_id, "rejected_outbox": str(exc)}
            )
            clear_item(config, item.queue_id)
            continue
        if submission is None:
            continue
        try:
            # Recipient comes from the QUEUE ITEM, never from the outbox.
            pending_draft = propose(
                page, config, item.chat, submission.body,
                sources=submission.sources,
                quoted=(item.messages[-1]["text"] if item.messages else ""),
                # Carry the count forward, or MAX_REVISIONS can never be hit.
                revision=item.revision,
            )
        except Exception as exc:
            result["actions"].append(
                {"queue_id": item.queue_id, "propose_failed": str(exc)}
            )
            continue
        clear_item(config, item.queue_id)
        result["actions"].append({
            "queue_id": item.queue_id,
            "drafted": pending_draft.draft.draft_id,
            "recipient": item.chat,
        })
    return len(result["actions"]) - before


def _why(outcome: dict) -> str:
    """The reason a drafting run failed, as the self-chat should state it."""
    for key in ("context_unavailable", "error"):
        reason = str(outcome.get(key) or "").strip()
        if reason:
            return reason
    return "the drafting run failed without saying why"


def _count_context_failure(config: Config, item: QueueItem,
                           reason: str = "") -> None:
    """Keep the item queued, but count the failure.

    The message stays in the queue precisely so a passing outage costs nothing
    but a delay. The counter exists so a long one does not sit here silently.
    The reason is kept so the notice can state what actually went wrong rather
    than assume.
    """
    item.attempts = int(item.attempts) + 1
    if reason:
        item.last_context_error = reason
    try:
        write_queue_item(config, item)
    except ContractError:
        pass


def _stall_note(item: QueueItem, cli_ok: bool = True, cli_detail: str = "") -> str:
    """What the self-chat is told about an undraftable reply.

    It names the layer that is actually broken. The old notice blamed Google's
    weekly token expiry whatever had happened, and on 2026-10-03 that was
    wrong twice over: the handshake said `workspace-mcp status=pending`, but
    underneath it the Claude CLI itself was failing, so `reauth` would have
    fixed nothing and Google was never involved. `drafter.cli_healthy` settles
    which it is before anything is claimed.
    """
    reason = item.last_context_error or "Gmail and Calendar were unreachable"
    repeat = "STILL cannot" if item.stall_notices else "cannot"
    if not cli_ok:
        # The CLI cannot run, so the handshake verdict above is a symptom.
        # Say so plainly, or the next three days go the way the last three did.
        body = (
            f"The cause is NOT Google and NOT WhatsApp: {cli_detail}.\n\n"
            f"The handshake reported `{reason}`, which is a symptom — an "
            f"unauthenticated CLI reports its MCP servers as still "
            f"connecting.\n\nTo check and fix:\n"
            f"  claude -p ok --strict-mcp-config     # fails = the CLI\n"
            f"  claude  /login                       # then sign in again"
        )
    else:
        body = (
            f"Last reason: {reason}\n\nThe Claude CLI itself runs, so this is "
            f"Gmail/Calendar access.\n\nTo look into it:\n"
            f"  uv run wa-agent reauth     # if it mentions Google auth\n"
            f"  tail -40 .wa-agent/daemon.log     # otherwise, read the reason"
        )
    return (
        f"⚠️ I {repeat} draft a reply to {item.chat} — {item.attempts} "
        f"attempts — and I will not answer from memory.\n\n{body}\n\n"
        f"The message is still queued and I will draft it as soon as access "
        f"returns. Nothing has been sent."
    )


def _report_stalled_items(page, config: Config, result: dict) -> None:
    """Say in the self-chat that a reply cannot be drafted, and keep saying it.

    Retrying forever with nothing shown is the failure mode this avoids: the
    incoming message has already been marked read, so from the other side it
    looks answered-and-ignored while the queue quietly spins.

    Said once was not enough. A latched flag announced the 2026-09-30 outage on
    its sixth attempt and then went silent for three days and 1815 further
    refusals -- the one state where the agent answers nobody is the one state
    it must not be quiet about. So the threshold moves: each notice pushes the
    next one STALL_RENOTIFY_ATTEMPTS further out, which is a repeat roughly
    every six hours at a 120s tick rather than every tick.
    """
    checked: tuple[bool, str] | None = None
    for item in read_queue(config):
        if item.queue_id.startswith(SUMMARY_PREFIX):
            continue
        due = CONTEXT_STALL_ATTEMPTS + item.stall_notices * STALL_RENOTIFY_ATTEMPTS
        if item.attempts < due:
            continue
        # Ask once per tick, and only when about to speak: the answer decides
        # which layer the note blames, and a wrong cure wasted three days.
        if checked is None:
            checked = cli_healthy()
            result["actions"].append({"cli_check": checked[1]})
        try:
            post_note(page, _stall_note(item, *checked))
        except Exception as exc:
            # Not counted: an unsent notice must be retried, not forgotten.
            result["actions"].append({"stall_notice_failed": str(exc)})
            continue
        item.stalled_notified = True
        item.stall_notices = int(item.stall_notices) + 1
        write_queue_item(config, item)
        result["actions"].append({"stalled": item.queue_id, "chat": item.chat,
                                  "notice": item.stall_notices,
                                  "attempts": item.attempts})


def _rotation_blocks(page, config: Config, result: dict) -> bool:
    """Warn about the rotation deadline; report whether the tick must stop.

    Warnings go out while the session still works, because afterwards there is
    no self-chat to warn through. Stopping is opt-in (WA_ENFORCE_ROTATION):
    the clock is this project's own policy, and WhatsApp Web keeps working past
    it, so enforcing by default would strand a healthy agent.
    """
    state = read_state(config)
    if state is None:
        return False

    threshold = due_warning(config, state)
    if threshold is not None:
        try:
            post_note(page, render_warning(config, state))
        except Exception as exc:
            result["actions"].append({"rotation_warning_failed": str(exc)})
        else:
            mark_announced(config, state, threshold)
            result["actions"].append({"rotation_warning": f"{threshold:g}h left"})

    left = hours_left(state, config.rotate_after_hours)
    if left > 0:
        return False
    result["session_overdue_hours"] = round(-left, 2)
    if not config.enforce_rotation:
        return False
    result["blocked"] = (
        "session past the rotation policy — run `uv run wa-login` "
        "(set WA_ENFORCE_ROTATION=0 to keep running instead)"
    )
    return True


def _nothing_to_answer(messages: list[dict], chat: str) -> str:
    """Why this chat must not be drafted for, or "" if it is answerable.

    `quoted` is the LAST captured message, and nothing checked who sent it. On
    2026-09-08 the newest message in a chat was a photo with no caption --
    `extract_messages` drops rows with no text, by design, because that is how
    date separators and encryption notices are excluded -- so the last message
    with text was the USER'S OWN reply from the night before. The daemon
    drafted an answer to something the user had written himself.

    In a `reply` chat the other party is the chat, so a message whose sender is
    not the chat name came from us. Refusing costs a drafting run that would
    have been nonsense anyway; the chat is already read, and a real message
    from them makes it unread again and queues it normally.

    A photo with no caption is not answerable either: the drafter cannot see
    it, and inventing a reply to an image is worse than saying nothing.
    """
    if not messages:
        return "nothing with text was captured"
    last = messages[-1]
    sender = (last.get("sender") or "").strip()
    if not sender:
        return "the newest message has no identifiable sender"
    if sender != chat:
        return f"the newest message is your own ({sender!r}), not theirs"
    return ""


def _queue_id(chat: str) -> str:
    digest = hashlib.sha256(chat.encode("utf-8")).hexdigest()[:10]
    return f"{digest}-{int(datetime.now(timezone.utc).timestamp())}"


def _queue_revision(config: Config, entry: dict, instructions: str) -> dict:
    """Turn an EDIT into a fresh drafting job, with a bound on revisions."""
    draft_id = entry["draft_id"]
    revision = int(entry.get("revision", 0)) + 1
    retire_draft(config, draft_id, f"superseded by EDIT (revision {revision})")
    if revision > MAX_REVISIONS:
        return {"draft_id": draft_id, "edit_refused":
                f"revision cap {MAX_REVISIONS} reached; ask in a session instead"}
    # The redraft answers the SAME message, so it carries it. Without it the
    # new draft had `quoted=""`, which `deliver` reads as "nothing to check":
    # the edited-message guard was skipped for every EDIT, and the model was
    # asked to revise a reply without being shown what it replied to.
    quoted = str(entry.get("quoted") or "")
    if not quoted:
        return {"draft_id": draft_id, "edit_refused":
                "the message it answered was not kept, so a redraft could not "
                "be checked against it. A new message in that chat starts a "
                "fresh draft"}
    item = QueueItem(
        queue_id=_queue_id(entry["recipient"]),
        chat=entry["recipient"],
        messages=[{"sender": entry["recipient"], "text": quoted}],
        edit_instructions=instructions,
        previous_body=entry.get("body", ""),
        revision=revision,
    )
    write_queue_item(config, item)
    return {"draft_id": draft_id, "edit_queued": item.queue_id, "revision": revision}
