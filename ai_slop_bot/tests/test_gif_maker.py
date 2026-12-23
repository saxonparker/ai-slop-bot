"""GIF mode: sheet slicing, command parsing, the bot pipeline, and the form."""

import io
import json
from pathlib import Path
import sys
from unittest.mock import patch

from PIL import Image
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ai_slop_dispatch"))

# pylint: disable=wrong-import-position,redefined-outer-name
import ai_slop_dispatch
import generation_modal as modal
import gif_maker
import image_upload
import parsing
from tests.test_balance_enforcement import bot, invoke  # noqa: F401  pylint: disable=unused-import
from tests.test_generation_modal import PARAMS, filled, inputs, opened, slash, switch
from usage import GenerationResult


COLORS = [(row * 80, column * 80, 128) for row in range(4) for column in range(4)]


def sheet(width=400, height=400):
    image = Image.new("RGB", (width, height))
    for index, color in enumerate(COLORS):
        row, column = divmod(index, 4)
        image.paste(color, (round(column * width / 4), round(row * height / 4),
                            round((column + 1) * width / 4), round((row + 1) * height / 4)))
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


# ── slicing ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("size,frame_size", [
    ((400, 400), (96, 96)), ((1023, 577), (246, 138)), ((4096, 2048), (480, 240)),
])
def test_sheet_becomes_ordered_looping_frames(size, frame_size):
    with Image.open(io.BytesIO(gif_maker.render(sheet(*size), 4))) as gif:
        assert (gif.format, gif.n_frames, gif.info["loop"]) == ("GIF", 16, 0)
        assert abs(gif.width - frame_size[0]) <= 1 and abs(gif.height - frame_size[1]) <= 1
        for index, color in enumerate(COLORS):
            gif.seek(index)
            frame = gif.convert("RGB")
            # Corners too: a neighboring cell must never bleed into a frame.
            for point in ((0, 0), (gif.width // 2, gif.height // 2), (gif.width - 1, gif.height - 1)):
                assert all(abs(a - b) <= 8 for a, b in zip(frame.getpixel(point), color))


@pytest.mark.parametrize("seconds", range(1, 7))
def test_length_sets_playback_speed(seconds):
    with Image.open(io.BytesIO(gif_maker.render(sheet(), seconds))) as gif:
        total = 0
        for index in range(gif.n_frames):
            gif.seek(index)
            total += gif.info["duration"]
    assert total == pytest.approx(seconds * 1000, abs=80)


def test_unusable_sheet_is_an_error():
    with pytest.raises(ValueError, match="too small"):
        gif_maker.render(sheet(1, 1), 4)


# ── commands ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("command,length", [
    ("--gif a fox", None), ("-gif a fox", None), ("\u2014gif a fox", None),
    ("--gif 2 a fox", 2), ("-i -gif 2 a fox", 2), ("a fox --gif", None),
])
def test_gif_flag_is_animated_image_mode(command, length):
    parsed = parsing.parse_command(command)
    assert (parsed.mode, parsed.gif, parsed.gif_duration, parsed.prompt_text) == ("image", True, length, "a fox")


def test_g_is_still_gallery_and_i_is_still_a_still():
    assert parsing.parse_command("-g").gallery and not parsing.parse_command("-g").gif
    assert not parsing.parse_command("-i a fox").gif


def test_length_and_provider_precedence():
    def resolved(command, saved):
        parsed = parsing.apply_defaults(parsing.parse_command(command), saved)
        return parsed.gif_duration, parsed.backend_override
    saved = {"gif_duration": "2", "image_backend": "openai"}
    assert resolved("--gif 5 -b gemini a fox", saved) == (5, "gemini")
    assert resolved("--gif a fox", saved) == (2, "openai")
    assert resolved("--gif a fox", {}) == (4, None)
    assert resolved("-i a fox", saved) == (None, "openai")


# ── bot ──────────────────────────────────────────────────────────────────────

def test_gif_is_rendered_uploaded_and_posted_like_an_image(bot):  # noqa: F811
    provider = bot.providers.get_image_provider.return_value
    provider.generate.return_value = GenerationResult(sheet(), "grok", "test-model", 1, 1, 0.04)
    invoke("--gif 2 a fox")
    assert provider.generate.call_args.args[0] == gif_maker.sheet_prompt("a fox")
    prompt, content = bot.upload.call_args.args
    assert prompt == "a fox"  # The gallery title comes from this, not the sheet instructions.
    assert bot.upload.call_args.kwargs["extension"] == "gif"
    with Image.open(io.BytesIO(content)) as gif:
        assert (gif.format, gif.info["duration"]) == ("GIF", 120)
    bot.slack.post_image_response.assert_called_once_with(
        "https://hooks/x", "bob", "a fox", "https://example.com/result")
    bot.record.assert_called_once()


def test_still_images_are_unchanged(bot):  # noqa: F811
    invoke("-i a fox")
    assert bot.providers.get_image_provider.return_value.generate.call_args.args[0] == "a fox"
    assert bot.upload.call_args.args == ("a fox", "generated")
    assert bot.upload.call_args.kwargs["extension"] == "jpeg"


def test_paid_sheet_is_recorded_when_slicing_fails(bot):  # noqa: F811
    result = GenerationResult(b"not an image", "grok", "test-model", 1, 1, 0.04)
    bot.providers.get_image_provider.return_value.generate.return_value = result
    invoke("--gif a fox")
    bot.record.assert_called_once_with("bob", result)
    bot.upload.assert_not_called()
    bot.slack.post_error.assert_called_once()


@pytest.mark.parametrize("command,expected", [
    ("--gif 0 a fox", "1 to 6 seconds"), ("--gif 99 red balloons", "1 to 6 seconds"),
    ("--gif -v a fox", "cannot be combined with -v"),
    ("--gif --edit-video https://example.com/a.mp4 a fox", "cannot be combined with -v"),
    ("--gif -bufo a fox", "--gif"), ("--gif -s a fox", "--gif"),
    ("--gif -r 720 a fox", "-r can only be used with -v"),
])
def test_unsupported_combinations_are_rejected_before_billing(bot, command, expected):  # noqa: F811
    invoke(command)
    assert expected in bot.slack.post_ephemeral.call_args.args[1]
    bot.providers.get_image_provider.assert_not_called()
    bot.providers.get_video_provider.assert_not_called()


@patch("image_upload.boto3.client")
def test_gif_upload_keeps_animation_and_content_type(client):
    content = gif_maker.render(sheet(), 4)
    assert image_upload.upload_to_s3("a fox", content, extension="gif").endswith(".gif")
    call = client.return_value.upload_fileobj.call_args
    assert call.args[0].getvalue() == content
    assert call.kwargs["ExtraArgs"]["ContentType"] == "image/gif"


# ── form ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("command", ["--gif", "-gif", "\u2014gif", "--gif --upload"])
def test_bare_flag_opens_the_image_form_set_to_gif(command):
    with patch.object(ai_slop_dispatch, "_slack_api_post") as slack, \
            patch.object(ai_slop_dispatch, "_publish") as publish:
        ai_slop_dispatch.dispatch(slash(command), None)
    publish.assert_not_called()
    view = slack.call_args.args[1]["view"]
    assert json.loads(view["private_metadata"])["mode"] == "image"
    assert inputs(view)["image_format"]["element"]["initial_option"]["value"] == "gif"
    assert inputs(view)["gif_duration"]["element"]["initial_option"]["value"] == "4"


def test_form_submission_reaches_the_bot(bot):  # noqa: F811
    view = switch(opened("image"), image_format="gif")
    errors, message = modal.submission(filled(view, gif_duration="3"))
    assert not errors
    assert (message["generation"]["gif"], message["generation"]["gif_duration"]) == (True, 3)
    provider = bot.providers.get_image_provider.return_value
    provider.generate.return_value = GenerationResult(sheet(), "grok", "test-model", 1, 1, 0.04)
    invoke(**message)
    with Image.open(io.BytesIO(bot.upload.call_args.args[1])) as gif:
        assert gif.info["duration"] == 190


def test_still_form_has_no_length_and_submits_no_gif():
    view = opened("image")
    assert "gif_duration" not in inputs(view)
    _, message = modal.submission(filled(view))
    assert "gif" not in message["generation"]


def test_draft_survives_type_provider_and_format_switches():
    view = switch(opened("image", image_format="gif"), "video", gif_duration="2")
    assert "image_format" not in inputs(view)
    view = switch(switch(view, "image"), backend="openai")
    assert inputs(view)["gif_duration"]["element"]["initial_option"]["value"] == "2"
    view = switch(switch(view, image_format="still"), image_format="gif")
    assert inputs(view)["gif_duration"]["element"]["initial_option"]["value"] == "2"


@pytest.mark.parametrize("command,length", [("--modal --gif 3 a fox", "3"), ("--modal --gif 99 a fox", "6"),
                                            ("--modal --gif 0 a fox", "1"), ("--modal --gif a fox", "2")])
def test_prefill_uses_flag_then_saved_default(command, length):
    options = modal.command_options(command, ai_slop_dispatch._normalize_flag_token)  # pylint: disable=protected-access
    view = modal.initial_view(PARAMS, options, saved={"gif_duration": "2"})
    assert options["prompt"] == "a fox"
    assert inputs(view)["gif_duration"]["element"]["initial_option"]["value"] == length


def test_edit_and_invalid_values_are_validated():
    view = opened("image", image_format="gif", image_op="edit")
    assert modal.submission(filled(view))[0]
    errors, message = modal.submission(filled(opened("image", image_format="gif"), gif_duration="7"))
    assert "image_gif_duration_block" in errors and message is None


def test_retry_restores_form_and_command_requests():
    _, message = modal.submission(filled(opened("image", image_format="gif"), gif_duration="5"))
    for request in (message, {"source": "slash", "prompt": "--gif 5 a fox"}):
        options, _ = modal.retry_options(request, ai_slop_dispatch._normalize_flag_token)  # pylint: disable=protected-access
        view = modal.initial_view(PARAMS, options)
        assert inputs(view)["gif_duration"]["element"]["initial_option"]["value"] == "5"


def test_help_documents_gifs():
    assert "--gif [seconds] <prompt>" in ai_slop_dispatch.HELP_TEXT
