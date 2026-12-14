"""Retry buttons on failed generations, from the bot's error post to the reopened form.

Requests fail through the bot's Lambda entry point (providers and Slack mocked
as in test_balance_enforcement), are stored in an in-memory retries table, and
are reopened by clicking Retry through the dispatch Lambda.
"""

import json
import sys
import time
from unittest.mock import patch

import pytest

sys.path.append(".")

import retries  # noqa: E402  pylint: disable=wrong-import-position
import slack  # noqa: E402  pylint: disable=wrong-import-position
from tests.test_balance_enforcement import bot, invoke  # noqa: E402,F401  pylint: disable=wrong-import-position,unused-import
from tests.test_generation_modal import (  # noqa: E402  pylint: disable=wrong-import-position
    PARAMS, ai_slop_dispatch, filled, inputs, interaction, modal,
)


class FakeTable:
    """The DynamoDB calls retries makes, kept in memory."""

    def __init__(self):
        self.items = {}
        self.failure = None

    def put_item(self, Item):  # pylint: disable=invalid-name
        if self.failure:
            raise self.failure
        self.items[Item["retry_id"]] = dict(Item)

    def get_item(self, Key):  # pylint: disable=invalid-name
        if self.failure:
            raise self.failure
        item = self.items.get(Key["retry_id"])
        return {"Item": dict(item)} if item else {}


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("RETRIES_TABLE_NAME", "test-retries")
    fake = FakeTable()
    monkeypatch.setattr(retries, "_table", lambda: fake)
    return fake


@pytest.fixture
def declined(bot):  # pylint: disable=redefined-outer-name
    """Every provider declines, as content moderation would."""
    for mode in ("text", "image", "video"):
        provider = getattr(bot.providers, f"get_{mode}_provider").return_value
        provider.generate.side_effect = RuntimeError("Grok denied this request — flagged by content moderation.")
        provider.chat.side_effect = provider.generate.side_effect
    return bot


def click_retry(retry_id, user="bob"):
    payload = {
        "type": "block_actions", "trigger_id": "trig",
        "response_url": "https://hooks.slack.example/retry",
        "channel": {"id": "C9", "name": "random"},
        "user": {"id": "U1", "username": user},
        "actions": [{"action_id": "generation_retry", "value": retry_id}],
    }
    with patch.object(ai_slop_dispatch, "_slack_api_post") as slack_api, \
            patch.object(ai_slop_dispatch, "_publish") as publish:
        response = ai_slop_dispatch.dispatch(interaction(payload), None)
    assert response["body"] == ""
    publish.assert_not_called()
    method, body = slack_api.call_args.args
    assert (method, body["trigger_id"]) == ("views.open", "trig")
    return body["view"]


def prompt_of(view):
    return inputs(view)["prompt"]["element"].get("initial_value", "")


def draft_of(view):
    metadata = json.loads(view["private_metadata"])
    return metadata["drafts"][metadata["mode"]]


def notice_of(view):
    block = view["blocks"][1]
    return block["elements"][0]["text"] if block["type"] == "context" else ""


def submit_form(message):
    """Send a form's queued message through the bot's Lambda entry point."""
    invoke(message["prompt"], **{key: value for key, value in message.items() if key != "prompt"})


PICKED_URL = "https://hooks.slack.example/picked"


def response_urls(filled_view):
    """The response_urls Slack sends for a submitted form's conversation picker."""
    picked = filled_view["state"]["values"][modal.POST_TO_BLOCK]["post_to"]["selected_conversation"]
    return [{"block_id": modal.POST_TO_BLOCK, "action_id": "post_to",
             "channel_id": picked, "response_url": PICKED_URL}]


def submit_retry(view, **changes):
    """Submit a reopened generation form as Slack does."""
    view = filled(view, **changes)
    return modal.submission(view, response_urls(view))


# ── Slack payload ────────────────────────────────────────────────────────────

def test_error_with_retry_is_private_and_carries_the_button():
    with patch("slack.requests.post") as post:
        slack.post_error("https://hooks/x", "Denied <by> moderation" + "!" * 4000, retry_id="r1")
    payload = json.loads(post.call_args.kwargs["data"])
    assert payload["response_type"] == "ephemeral"
    assert payload["text"].startswith("Denied <by> moderation")
    assert len(payload["blocks"][0]["text"]["text"]) == 3000
    assert payload["blocks"][1] == slack.retry_action("r1")
    assert payload["blocks"][1]["elements"][0]["action_id"] == "generation_retry"
    with patch("slack.requests.post") as post:
        slack.post_error("https://hooks/x", "boom")
    assert json.loads(post.call_args.kwargs["data"]) == {"text": "boom"}


# ── Form requests round-trip ────────────────────────────────────────────────

@pytest.mark.parametrize("mode,options,changes", [
    ("text", {"backend": "anthropic"}, {"search": "required", "potato": ["on"]}),
    ("text", {"backend": "grok"}, {"output": "emoji"}),
    ("image", {"backend": "openai", "image_op": "edit", "urls": "https://example.com/a.png"}, {}),
    ("video", {"backend": "gemini"}, {"duration": "4"}),
    ("video", {"backend": "grok", "video_op": "extend"}, {"video_url": "https://example.com/v.mp4", "duration": "5"}),
])
def test_declined_form_request_reopens_with_the_same_settings(
        table, declined, mode, options, changes):  # pylint: disable=redefined-outer-name,unused-argument
    errors, message = modal.submission(filled(modal.initial_view(PARAMS, {"mode": mode, "prompt": "a fox", **options}),
                                              **changes))
    assert not errors
    submit_form(message)

    retry_id = declined.slack.post_error.call_args.kwargs["retry_id"]
    assert "flagged by content moderation" in declined.slack.post_error.call_args.args[1]
    view = click_retry(retry_id, user="alice")
    assert prompt_of(view) == "a fox"
    assert notice_of(view) == ""
    errors, again = submit_retry(view)
    assert not errors
    assert again["generation"] == message["generation"]
    assert again["reference_images"] == message["reference_images"]
    assert again["source_video"] == message["source_video"]


def test_reopened_video_keeps_every_setting_but_asks_for_uploads_again(
        table, declined):  # pylint: disable=redefined-outer-name,unused-argument
    form = modal.initial_view(PARAMS, {"mode": "video", "backend": "grok", "prompt": "<AUDIO_0> a fox"})
    errors, message = modal.submission(filled(
        form, role="reference", duration="6", resolution="720p", urls="https://example.com/a.png",
        voices=["eve"], custom_voices="myvoice", potato=["on"],
        upload_images=[{"id": "F1", "name": "fox.png"}],
    ))
    assert not errors
    submit_form(message)

    retry_id = declined.slack.post_error.call_args.kwargs["retry_id"]
    stored = json.loads(table.items[retry_id]["request"])
    assert "response_url" not in stored and table.items[retry_id]["user"] == "alice"
    view = click_retry(retry_id, user="alice")
    draft = draft_of(view)
    assert {key: draft[key] for key in ("backend", "role", "duration", "resolution", "urls",
                                        "voices", "custom_voices", "potato", "images")} == {
        "backend": "grok", "role": "reference", "duration": "6", "resolution": "720p",
        "urls": "https://example.com/a.png", "voices": ["eve"], "custom_voices": "myvoice",
        "potato": ["on"], "images": [],
    }
    assert notice_of(view) == "Add your 1 uploaded file again; uploads can't be carried over."
    errors, again = submit_retry(view, upload_images=[{"id": "F2", "name": "fox.png"}])
    assert not errors
    assert again["generation"] == message["generation"]
    assert [ref["value"] for ref in again["reference_images"]] == ["https://example.com/a.png", "F2"]


# ── Where retried results post ──────────────────────────────────────────────

def test_retried_form_posts_publicly_where_retry_was_clicked(table, bot):  # pylint: disable=redefined-outer-name
    retry_id = retries.save({"source": "slash", "prompt": "-i a fox", "user": "bob"})
    view = click_retry(retry_id)
    # The Retry click's response_url can only post privately; the picker gets a public one.
    assert json.loads(view["private_metadata"])["context"]["response_url"] == ""
    picker = inputs(view)["post_to"]
    assert picker["block_id"] == modal.POST_TO_BLOCK
    assert {key: picker["element"][key] for key in (
        "type", "initial_conversation", "default_to_current_conversation", "response_url_enabled")} == {
        "type": "conversations_select", "initial_conversation": "C9",
        "default_to_current_conversation": True, "response_url_enabled": True,
    }
    assert "Results post to" not in json.dumps(view["blocks"])
    errors, message = submit_retry(view)
    assert not errors
    assert (message["response_url"], message["channel_id"], message["channel_name"]) == (
        PICKED_URL, "C9", "random")

    submit_form(message)
    assert bot.slack.post_image_response.call_args.args[0] == PICKED_URL


def test_retried_form_needs_a_conversation_but_does_not_expire(table):  # pylint: disable=redefined-outer-name
    view = click_retry(retries.save({"source": "slash", "prompt": "-i a fox", "user": "bob"}))
    errors, message = modal.submission(filled(view))
    assert errors == {modal.POST_TO_BLOCK: "Choose where to post the result."} and message is None

    metadata = json.loads(view["private_metadata"])
    metadata["opened_at"] -= 2 * 60 * 60
    errors, message = submit_retry({**view, "private_metadata": json.dumps(metadata)}, post_to="C7")
    assert not errors
    # Another conversation's name is unknown, so it isn't reported as the original's.
    assert (message["channel_id"], message["channel_name"]) == ("C7", "")


def test_switching_type_keeps_the_picked_conversation(table):  # pylint: disable=redefined-outer-name
    view = click_retry(retries.save({"source": "slash", "prompt": "-i a fox", "user": "bob"}))
    switched = modal.updated_view(filled(view, post_to="C7"), [{"action_id": "mode_video", "value": "video"}])
    assert inputs(switched)["post_to"]["element"]["initial_conversation"] == "C7"


# ── Commands ─────────────────────────────────────────────────────────────────

def test_declined_command_reopens_the_form_with_its_flags(table, declined):  # pylint: disable=redefined-outer-name,unused-argument
    invoke("-v 6 -b grok -r 720 --voice eve -p a fox [in the snow]")
    view = click_retry(declined.slack.post_error.call_args.kwargs["retry_id"])
    assert prompt_of(view) == "a fox [in the snow]"
    draft = draft_of(view)
    assert json.loads(view["private_metadata"])["mode"] == "video"
    assert (draft["backend"], draft["duration"], draft["resolution"], draft["voices"], draft["potato"]) == (
        "grok", "6", "720p", ["eve"], ["on"])


@pytest.mark.parametrize("command,error", [
    ("-i -r 720 a fox", "-r can only be used with -v."),
    ("-v --edit-video https://example.com/v.mp4 --ref https://example.com/a.png a fox",
     "--edit-video/--extend-video cannot be combined"),
])
def test_rejected_options_offer_retry_without_generating(table, bot, command, error):  # pylint: disable=redefined-outer-name
    invoke(command)
    for mode in ("text", "image", "video"):
        getattr(bot.providers, f"get_{mode}_provider").return_value.generate.assert_not_called()
    call = bot.slack.post_ephemeral.call_args
    assert error in call.args[1]
    assert call.kwargs["retry_id"] in table.items
    assert prompt_of(click_retry(call.kwargs["retry_id"])) == "a fox"


def test_settings_the_form_cannot_show_are_explained_and_the_prompt_kept(table):  # pylint: disable=redefined-outer-name
    retry_id = retries.save({"source": "slash", "prompt": "-i -b claude a fox", "user": "bob"})
    view = click_retry(retry_id)
    assert prompt_of(view) == "a fox"
    assert json.loads(view["private_metadata"])["mode"] == "image"
    assert notice_of(view).startswith("Some settings could not be restored. Choose a image provider")


def test_long_command_prompts_are_shortened_to_fit_the_form(table):  # pylint: disable=redefined-outer-name
    view = click_retry(retries.save({"source": "slash", "prompt": "x" * 3500, "user": "bob"}))
    assert prompt_of(view) == "x" * 3000
    assert "shortened" in notice_of(view)


# ── Continue turns ───────────────────────────────────────────────────────────

def test_failed_continue_turn_reopens_the_continue_form(table, declined, monkeypatch):  # pylint: disable=redefined-outer-name,unused-argument
    monkeypatch.setenv("CONVERSATIONS_TABLE_NAME", "test-conversations")
    conversation = {"turn_count": 1, "messages": [{"role": "user", "content": "cats"}],
                    "flags": {"backend": "", "potato": False, "emoji": False}}
    with patch("ai_slop_bot.conversations.get", return_value=conversation):
        invoke("more cats", source="conversation", conversation_id="conv1")
    view = click_retry(declined.slack.post_error.call_args.kwargs["retry_id"])
    assert view["callback_id"] == "ai_slop_continue"
    assert view["blocks"][0]["element"]["initial_value"] == "more cats"
    assert json.loads(view["private_metadata"])["conversation_id"] == "conv1"
    assert inputs(view)["post_to"]["element"]["initial_conversation"] == "C9"

    def submit(urls):
        payload = {"type": "view_submission", "user": {"id": "U1", "username": "bob"},
                   "view": filled(view), "response_urls": urls}
        with patch.object(ai_slop_dispatch, "_publish") as publish:
            response = ai_slop_dispatch.dispatch(interaction(payload), None)
        return json.loads(response["body"] or "{}"), publish

    body, publish = submit([])
    assert body["errors"] == {modal.POST_TO_BLOCK: "Choose where to post the reply."}
    publish.assert_not_called()
    body, publish = submit(response_urls(filled(view)))
    assert body == {}
    sent = publish.call_args.args[0]
    assert (sent["conversation_id"], sent["prompt"], sent["response_url"], sent["channel_id"]) == (
        "conv1", "more cats", PICKED_URL, "C9")


def test_conflicting_continue_turn_offers_retry(table, bot, monkeypatch):  # pylint: disable=redefined-outer-name
    monkeypatch.setenv("CONVERSATIONS_TABLE_NAME", "test-conversations")
    provider = bot.providers.get_text_provider.return_value
    provider.chat.return_value = provider.generate.return_value
    conversation = {"turn_count": 1, "messages": [{"role": "user", "content": "cats"}],
                    "flags": {"backend": "", "potato": False, "emoji": False}}
    with patch("ai_slop_bot.conversations.get", return_value=conversation), \
            patch("ai_slop_bot.conversations.append_turn", return_value=False):
        invoke("more cats", source="conversation", conversation_id="conv1")
    call = bot.slack.post_ephemeral.call_args
    assert "at the same time" in call.args[1]
    assert json.loads(table.items[call.kwargs["retry_id"]]["request"])["prompt"] == "more cats"


# ── When there is no Retry ──────────────────────────────────────────────────

def test_account_commands_and_low_balances_get_no_retry(table, bot):  # pylint: disable=redefined-outer-name
    with patch("ai_slop_bot.usage.get_usage_summary", side_effect=RuntimeError("usage table offline")):
        invoke("--usage")
    assert bot.slack.post_error.call_args.kwargs["retry_id"] is None
    bot.balance.return_value = -100.0
    invoke("-i a fox")
    assert "retry_id" not in bot.slack.post_ephemeral.call_args.kwargs
    assert not table.items


def test_errors_still_post_without_a_table_or_when_saving_fails(table, declined, monkeypatch):  # pylint: disable=redefined-outer-name
    table.failure = RuntimeError("throttled")
    invoke("-i a fox")
    assert declined.slack.post_error.call_args.kwargs["retry_id"] is None
    monkeypatch.delenv("RETRIES_TABLE_NAME")
    invoke("-i a fox")
    assert declined.slack.post_error.call_count == 2
    assert declined.slack.post_error.call_args.kwargs["retry_id"] is None


@pytest.mark.parametrize("problem", ["other user", "expired", "missing"])
def test_retry_only_reopens_the_senders_current_request(table, problem):  # pylint: disable=redefined-outer-name
    retry_id = retries.save({"source": "slash", "prompt": "-i a secret fox", "user": "bob"})
    if problem == "expired":
        table.items[retry_id]["expires_at"] = int(time.time()) - 1
    view = click_retry("unknown" if problem == "missing" else retry_id,
                       user="alice" if problem == "other user" else "bob")
    assert prompt_of(view) == ""
    assert notice_of(view) == "That request is no longer available, so this form starts empty."


def test_unreadable_retry_still_opens_a_form(table):  # pylint: disable=redefined-outer-name
    retry_id = retries.save({"source": "slash", "prompt": "-i a fox", "user": "bob"})
    table.failure = RuntimeError("offline")
    view = click_retry(retry_id)
    assert prompt_of(view) == ""
    assert notice_of(view) == "Your last request could not be loaded, so this form starts empty."


def test_help_documents_retry():
    assert "*Retry* button" in ai_slop_dispatch.HELP_TEXT
