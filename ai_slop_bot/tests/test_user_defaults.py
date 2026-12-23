"""Saved per-user defaults: storage, precedence, and the command pipeline."""

from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ai_slop_dispatch"))

import generation_modal  # noqa: E402  pylint: disable=wrong-import-position
import parsing  # noqa: E402  pylint: disable=wrong-import-position
import providers  # noqa: E402  pylint: disable=wrong-import-position
import user_defaults  # noqa: E402  pylint: disable=wrong-import-position
from tests.test_balance_enforcement import bot, invoke  # noqa: E402,F401  pylint: disable=wrong-import-position,unused-import


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("USER_DEFAULTS_TABLE_NAME", "test-user-defaults")
    with patch("user_defaults.boto3.resource") as resource:
        yield resource.return_value.Table.return_value


@pytest.fixture
def saved(monkeypatch):
    """Patch the bot's saved-defaults read; tests set `saved.return_value`."""
    monkeypatch.setenv("USER_DEFAULTS_TABLE_NAME", "test-user-defaults")
    with patch("ai_slop_bot.user_defaults.load", return_value={}) as load:
        yield load


def apply(command, defaults, **kwargs):
    return parsing.apply_defaults(parsing.parse_command(command), defaults, **kwargs)


# ── storage ──────────────────────────────────────────────────────────────────

def test_disabled_until_table_is_configured(monkeypatch):
    monkeypatch.delenv("USER_DEFAULTS_TABLE_NAME", raising=False)
    with patch("user_defaults.boto3.resource") as resource:
        assert user_defaults.load("alice") == {}
    resource.assert_not_called()
    assert user_defaults.is_enabled() is False


def test_load_returns_supported_settings_only(table):
    table.get_item.return_value = {"Item": {"user": "alice", "defaults": {
        "text_backend": "grok", "grok_video_duration": "6", "image_backend": "retired", "unknown": "x",
    }}}
    assert user_defaults.load("alice") == {"text_backend": "grok", "grok_video_duration": "6"}
    table.get_item.assert_called_once_with(Key={"user": "alice"}, ConsistentRead=True)
    table.get_item.return_value = {}
    assert user_defaults.load("bob") == {}


def test_load_failure_is_reported_instead_of_guessing(table):
    table.get_item.side_effect = RuntimeError("throttled")
    with pytest.raises(RuntimeError, match="Could not load your saved defaults"):
        user_defaults.load("alice")


def test_save_replaces_the_user_item(table):
    user_defaults.save("alice", {"video_resolution": "480p", "text_search": "everything"})
    item = table.put_item.call_args.kwargs["Item"]
    assert item["user"] == "alice"
    assert item["defaults"] == {"video_resolution": "480p"}
    assert item["updated_at"]


def test_service_defaults_follow_deployment_settings(monkeypatch):
    for name in ("TEXT_BACKEND", "IMAGE_BACKEND", "VIDEO_BACKEND", "VIDEO_DURATION", "VIDEO_RESOLUTION"):
        monkeypatch.delenv(name, raising=False)
    assert [user_defaults.service_default(key) for key in user_defaults.OPTIONS] == [
        "openai", "auto", "grok", "4", "grok", "10", "8", "1080p",
    ]
    monkeypatch.setenv("TEXT_BACKEND", "anthropic")
    monkeypatch.setenv("IMAGE_BACKEND", "not-a-provider")
    monkeypatch.setenv("VIDEO_DURATION", "5")
    monkeypatch.setenv("VIDEO_RESOLUTION", "720")
    assert user_defaults.service_default("text_backend") == "anthropic"
    assert user_defaults.service_default("image_backend") == "grok"
    assert user_defaults.service_default("grok_video_duration") == "5"
    assert user_defaults.service_default("gemini_video_duration") == "4"
    assert user_defaults.service_default("video_resolution") == "720p"
    assert user_defaults.resolve("text_backend", {"text_backend": "gemini"}) == "gemini"


def test_saved_settings_match_providers_and_form_choices():
    for mode, registry in (("text", providers.TEXT_PROVIDERS), ("image", providers.IMAGE_PROVIDERS),
                           ("video", providers.VIDEO_PROVIDERS)):
        assert set(user_defaults.OPTIONS[f"{mode}_backend"]) == set(registry) == set(generation_modal.BACKENDS[mode])
        assert user_defaults.OPTIONS[f"{mode}_backend"][0] == next(iter(generation_modal.BACKENDS[mode]))
    form = {key: tuple(choices) for _, _, settings in generation_modal.DEFAULT_SECTIONS
            for key, _, choices in settings}
    assert form == user_defaults.OPTIONS


# ── precedence ───────────────────────────────────────────────────────────────

SAVED = {
    "text_backend": "anthropic", "text_search": "required", "image_backend": "openai",
    "video_backend": "grok", "grok_video_duration": "6", "gemini_video_duration": "4",
    "video_resolution": "480p",
}


def test_saved_defaults_fill_unset_options():
    text = apply("hello", SAVED)
    assert (text.backend_override, text.search_mode) == ("anthropic", "required")
    assert apply("-i a cat", SAVED).backend_override == "openai"
    video = apply("-v a cat", SAVED)
    assert (video.backend_override, video.video_duration, video.video_resolution) == ("grok", 6, "480p")


def test_explicit_options_beat_saved_defaults():
    text = apply("-b grok -t hello", SAVED)
    assert (text.backend_override, text.search_mode) == ("grok", "off")
    video = apply("-v 12 -r 1080 a cat", SAVED)
    assert (video.video_duration, video.video_resolution) == (12, "1080p")
    veo = apply("-v -b gemini a cat", SAVED)
    assert (veo.backend_override, veo.video_duration, veo.video_resolution) == ("gemini", 4, None)


def test_service_defaults_apply_when_nothing_is_saved(monkeypatch):
    monkeypatch.delenv("TEXT_BACKEND", raising=False)
    text = apply("hello", {})
    assert (text.backend_override, text.search_mode) == (None, "auto")
    video = apply("-v a cat", {})
    assert (video.backend_override, video.video_duration, video.video_resolution) == (None, None, None)


@pytest.mark.parametrize("command,defaults", [
    ("-b gemini hello", {"text_search": "required"}),
    ("hello", {"text_backend": "gemini", "text_search": "auto"}),
    ("-e hello", {"text_search": "required"}),
    ("-bufo hello", {"text_search": "required"}),
])
def test_unchosen_search_turns_off_where_unsupported(command, defaults):
    parsed = apply(command, defaults)
    assert parsed.search_mode == "off"
    assert parsed.search_error is None


def test_explicit_search_on_gemini_still_reaches_the_provider_check():
    assert apply("-s hello", {"text_backend": "gemini"}).search_mode == "required"


def test_video_defaults_skip_unsupported_operations():
    edit = apply("-v --edit-video https://example.com/a.mp4 restyle", SAVED)
    assert (edit.video_duration, edit.video_resolution) == (6, None)
    long_grok = {**SAVED, "grok_video_duration": "15"}
    assert apply("-v --ref https://example.com/a.png a cat", long_grok, has_references=True).video_duration == 10
    assert apply("-v 15 --ref https://example.com/a.png a cat", long_grok, has_references=True).video_duration == 15
    veo = apply("-v a cat", {**SAVED, "video_backend": "gemini"})
    assert (veo.backend_override, veo.video_duration, veo.video_resolution) == ("gemini", 4, None)


# ── command pipeline ─────────────────────────────────────────────────────────

def test_slash_video_uses_saved_provider_length_and_resolution(bot, saved):  # pylint: disable=redefined-outer-name
    saved.return_value = SAVED
    invoke("-v a surfing dog")
    saved.assert_called_once_with("bob")
    bot.providers.get_video_provider.assert_called_once_with("grok")
    kwargs = bot.providers.get_video_provider.return_value.generate.call_args.kwargs
    assert (kwargs["duration"], kwargs["resolution"]) == (6, "480p")


def test_failed_attempts_are_billed_at_the_saved_resolution(bot, saved):  # pylint: disable=redefined-outer-name
    saved.return_value = SAVED
    bot.providers.get_video_provider.return_value.generate.side_effect = RuntimeError("timed out")
    invoke("-v a surfing dog")
    assert bot.failed.call_args.kwargs["cost_estimate"] == pytest.approx(6 * 0.08)


def test_slash_text_uses_saved_provider_and_search(bot, saved):  # pylint: disable=redefined-outer-name
    saved.return_value = SAVED
    invoke("what's new")
    bot.providers.get_text_provider.assert_called_once_with("anthropic")
    assert bot.providers.get_text_provider.return_value.generate.call_args.kwargs["search_mode"] == "required"


def test_gemini_without_search_flags_answers_without_search(bot, saved):  # pylint: disable=redefined-outer-name
    invoke("-b gemini hello")
    assert bot.providers.get_text_provider.return_value.generate.call_args.kwargs["search_mode"] == "off"
    bot.slack.post_error.assert_not_called()


def test_explicit_option_conflicting_with_saved_provider_is_explained(bot, saved):  # pylint: disable=redefined-outer-name
    saved.return_value = {"video_backend": "gemini"}
    invoke("-v -r 720 a cat")
    bot.providers.get_video_provider.return_value.generate.assert_not_called()
    assert "use -b grok" in bot.slack.post_ephemeral.call_args.args[1]


@pytest.mark.parametrize("command", ["-u", "-g", "-pay 10", "-pay-test 5", "--report", "--credit bob 1"])
def test_account_commands_work_without_reading_defaults(bot, saved, command):  # pylint: disable=redefined-outer-name
    saved.side_effect = RuntimeError("table offline")
    with patch("ai_slop_bot.usage.get_usage_summary", return_value="usage"), \
            patch("ai_slop_bot.budget.get_balance_display", return_value=""), \
            patch("ai_slop_bot.budget.add_credit", return_value=1.0), \
            patch("ai_slop_bot.budget.generate_venmo_link", return_value="https://venmo.example"), \
            patch("ai_slop_bot.payments.create_sandbox_checkout", return_value="https://pay.example"):
        invoke(command)
    saved.assert_not_called()
    bot.slack.post_error.assert_not_called()


def test_form_submissions_are_not_overridden_by_saved_defaults(bot, saved):  # pylint: disable=redefined-outer-name
    saved.return_value = SAVED
    invoke("a cat", source="generation_modal", generation={
        "mode": "video", "backend": "grok", "prompt": "a cat", "duration": 10, "resolution": "1080p",
        "voices": [],
    })
    saved.assert_not_called()
    kwargs = bot.providers.get_video_provider.return_value.generate.call_args.kwargs
    assert (kwargs["duration"], kwargs["resolution"]) == (10, "1080p")


def test_unreadable_defaults_stop_generation(bot, saved):  # pylint: disable=redefined-outer-name
    saved.side_effect = RuntimeError("Could not load your saved defaults. Please try again shortly.")
    invoke("-v a cat")
    bot.providers.get_video_provider.return_value.generate.assert_not_called()
    assert "saved defaults" in bot.slack.post_error.call_args.args[1]
