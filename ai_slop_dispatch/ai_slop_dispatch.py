"""Dispatch Lambda for /slop-bot. Receives Slack webhook and publishes to SNS.

Routes served from the same Lambda:
  POST /ai-slop             — HTTP route for Slack slash-command payloads
  POST /slack/events        — Events API (JSON body); we act on link_shared
                              events for gallery links (Slack previews).
  POST /slack/interactions  — Slack interactivity (upload modals, shortcuts).
"""

import base64
import hashlib
import hmac
import json
import os
import time
import traceback
import urllib.parse
import urllib.request

import boto3
import generation_modal
import hall_of_fame
import retries
import user_defaults


CANONICAL_SLASH_COMMAND = "/slop-bot"
HTTP_SLASH_ROUTE = "/ai-slop"
# Message shortcut callback IDs configured in the Slack app -> bot message source.
MESSAGE_SHORTCUT_SOURCES = {
    "hall_of_fame_add": "hall_of_fame_shortcut",
    "make_emoji": "make_emoji",
}


HELP_TEXT = f"""*slop-bot* — AI text, image, and video generation

*Usage:*
  `{CANONICAL_SLASH_COMMAND}` — open the Text / Image / Video generation form
  `{CANONICAL_SLASH_COMMAND} --modal [flags] [prompt]` — open the form with your choices pre-filled
  `{CANONICAL_SLASH_COMMAND} --help` — show this command reference
  `{CANONICAL_SLASH_COMMAND} --defaults` — view and set your default providers, web search, GIF and video lengths, and resolution
    Options you choose in a command or the form win, then your defaults, then the service defaults.
  `{CANONICAL_SLASH_COMMAND} <prompt>` — text response
  `{CANONICAL_SLASH_COMMAND} -i <prompt>` — image generation
  `{CANONICAL_SLASH_COMMAND} --gif [seconds] <prompt>` — animated GIF (`-gif` also works)
    1-6s, default 4s; 16 frames for the price of one image, so shorter GIFs look smoother
  `{CANONICAL_SLASH_COMMAND} -v [seconds] <prompt>` — video generation
    Grok: default 10s, max 15s; Grok reference-to-video: max 10s; Veo: 4/6/8s, snaps to nearest
  `{CANONICAL_SLASH_COMMAND} -e <prompt>` — emoji-only text response
  `{CANONICAL_SLASH_COMMAND} -bufo <prompt>` or `{CANONICAL_SLASH_COMMAND} --bufo <prompt>` — sentiment-analyzed bufo-emoji-only rewrite using names from bufopedia.com
  `{CANONICAL_SLASH_COMMAND} -p <prompt>` — potato mode (sarcastic & rude)
  `{CANONICAL_SLASH_COMMAND} -b <backend> <prompt>` — use a specific backend
  `{CANONICAL_SLASH_COMMAND} -s <prompt>` — require a web lookup with source links
  `{CANONICAL_SLASH_COMMAND} -t <prompt>` — answer without web search
  Text replies use OpenAI by default and search automatically when useful. Search is also supported by Grok and Claude; Gemini replies do not search.
  Every text reply has a *Continue* button — click it to add a follow-up turn. Anyone can continue and pays for their own turns; `-p`, `-e`, `-b`, and the search mode from the first prompt carry over (`-bufo` is single-shot).
  When a request fails, the error has a *Retry* button that reopens the form with your prompt and settings filled in, from a command or the form; add uploaded files again.
  `{CANONICAL_SLASH_COMMAND} -u` or `{CANONICAL_SLASH_COMMAND} --usage` — show your usage stats and credit balance
  `{CANONICAL_SLASH_COMMAND} -g` or `{CANONICAL_SLASH_COMMAND} --gallery` — show the AI Slop Gallery link
  `{CANONICAL_SLASH_COMMAND} -pay <amount>` or `{CANONICAL_SLASH_COMMAND} --pay <amount>` — get credits and payment instructions
  `{CANONICAL_SLASH_COMMAND} -pay-test <amount>` or `{CANONICAL_SLASH_COMMAND} --pay-test <amount>` — test PayPal Sandbox; no real money or credits
  `{CANONICAL_SLASH_COMMAND} --report` (`-report` also works) — admin-only balance report; requires `ADMIN_USERS`
  `{CANONICAL_SLASH_COMMAND} --credit <user> <amount>` (`-credit` also works) — admin-only credit adjustment; requires `ADMIN_USERS`

*Hall of Fame:*
  Use a generated message's *… → Add to Hall of Fame* shortcut to save a favorite.
  Anyone with the gallery link can add or remove picks in its *Hall of Fame* tab.

*Custom emoji:*
  Use a generated photo's *… → Make emoji* shortcut to get a 128×128 PNG and a link to add it to Slack.

*Flags can be combined:*
  `{CANONICAL_SLASH_COMMAND} -p -i a beautiful sunset` — potato mode image
  `{CANONICAL_SLASH_COMMAND} -i -b openai a cat` — image with GPT Image
  `{CANONICAL_SLASH_COMMAND} --gif 2 -b gemini a corgi surfing` — 2-second GIF with Gemini
  `{CANONICAL_SLASH_COMMAND} -v -b gemini a corgi surfing` — video with Veo (native audio/dialogue)

*Reference images and videos:*
  `{CANONICAL_SLASH_COMMAND} -i --upload` — open an image prompt form with 1-3 uploaded references
  `{CANONICAL_SLASH_COMMAND} -i --edit` — open the same form for an uploaded image edit
  `{CANONICAL_SLASH_COMMAND} -i --edit make this watercolor` — open the form with the prompt pre-filled
  `{CANONICAL_SLASH_COMMAND} -i --edit <image-url> turn this into a watercolor painting` — edit an image from a URL
  `{CANONICAL_SLASH_COMMAND} -i --ref <image-url> make something in this style` — add an image reference; repeat for multiple references
  `{CANONICAL_SLASH_COMMAND} --gif --edit <image-url> make it wave` — animate an image; `--ref` and `--upload` work too
  `{CANONICAL_SLASH_COMMAND} -v --upload` — open a video prompt form for a start frame, loose references, or a source video
  `{CANONICAL_SLASH_COMMAND} -v --start <image-url> slow cinematic push in` — use an image URL as the start frame
  `{CANONICAL_SLASH_COMMAND} -v --ref <image-url> --ref <image-url> combine these subjects` — add image references
  `{CANONICAL_SLASH_COMMAND} -v --edit-video <video-url> restyle this clip` — edit an existing video (Grok only)
  `{CANONICAL_SLASH_COMMAND} -v --extend-video <video-url> keep the action going` — extend a video from its last frame (Grok only)
  Video edit/extend source files are mutually exclusive with reference images.
  Uploaded reference/source files are deleted from Slack after the bot downloads them.

*Video voices (Grok only):*
  `{CANONICAL_SLASH_COMMAND} -v --voice eve she pitches the product` — narrate with a preset voice
  `{CANONICAL_SLASH_COMMAND} -v --voice eve --voice leo they argue` — up to 3 voices; repeat the flag
  The upload form lists xAI's 28 built-in voices (eve, leo, helix, luna, ...); `--voice` also accepts custom voice ids.
  Tag voices in the prompt as `<AUDIO_0>`, `<AUDIO_1>`, `<AUDIO_2>` to control who speaks;
  untagged prompts get the tags appended automatically.

*Video resolution (Grok only):*
  `{CANONICAL_SLASH_COMMAND} -v -r 720 a corgi surfing` — pick 480, 720, or 1080 (`720p` also works)
  Defaults to 1080p. Voices and reference images are capped at 720p, so a higher `-r` is clamped.
  Not accepted with `--edit-video`/`--extend-video`: those match the source clip.
  Resolution drives price: 480p $0.08/sec, 720p $0.14/sec, 1080p $0.25/sec.
  A 10s clip runs $0.80 at 480p versus $2.50 at 1080p, so drop `-r` to spend less.

*Hidden directives:*
  `{CANONICAL_SLASH_COMMAND} tell me a joke [make it about dogs]` — text in `[brackets]` is sent to the AI but hidden from the channel
  `{CANONICAL_SLASH_COMMAND} what's the capital of France? ]asking for a friend[` — text in reverse `]brackets[` is shown in the channel but not sent to the AI

*Backends:*
  Text: `openai` (default), `grok`, `anthropic`, `gemini` (no web search)
  Image and GIF: `grok` (default), `gemini`, `openai`
  Video: `grok` (default), `gemini` (Veo 3.1)"""


_SMART_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"
_DASH_TRANSLATION = str.maketrans({ch: "-" for ch in _SMART_DASHES})
_LONG_FLAGS = {
    "--usage",
    "--report",
    "--gallery",
    "--pay",
    "--pay-test",
    "--upload",
    "--gif",
    "--modal",
    "--defaults",
    "--edit",
    "--edit-video",
    "--extend-video",
    "--ref",
    "--start",
    "--voice",
    "--resolution",
    "--credit",
    "--bufo",
    "--search",
    "--no-search",
}

# xAI's built-in voice roster, id -> gender label, offered in the upload modal.
# The --voice flag accepts any voice id, so custom voices and any roster
# additions work without redeploying dispatch.
PRESET_VOICES = generation_modal.PRESET_VOICES
MAX_VOICES = 3
# A Continue button's response_url lives 30 minutes; refuse older modal submissions.
CONTINUE_MODAL_MAX_AGE_SECONDS = 25 * 60


def _normalize_flag_token(token: str) -> str:
    """Normalize smart-punctuation variants only for flag matching."""
    lower = token.lower()
    normalized = lower.translate(_DASH_TRANSLATION)
    if normalized.startswith("--"):
        return normalized
    if lower[:1] in _SMART_DASHES:
        long_form = f"--{normalized[1:]}"
        if long_form in _LONG_FLAGS:
            return long_form
    return normalized


def dispatch(event, _):
    """Entry point for the dispatch Lambda. Routes by HTTP path."""
    try:
        if event.get("path") == hall_of_fame.API_PATH:
            return hall_of_fame.handle_http(event)
        if not _valid_slack_signature(event):
            return {"statusCode": 401, "body": "Invalid Slack signature."}
        path = event.get("path") or ""
        if path.endswith("/slack/events"):
            return _handle_event(event)
        if path.endswith("/slack/interactions"):
            return _handle_interaction(event)
        return _handle_slash_command(event)
    # pylint: disable=broad-except
    except Exception as exc:
        print("DISPATCH ERROR: " + str(exc))
        traceback.print_exc()
        return _json_response(str(exc))
    # pylint: enable=broad-except


def _valid_slack_signature(event):
    """Authenticate callers before trusting usernames or admin credit commands."""
    secret = os.environ.get("SLACK_SIGNING_SECRET")
    if not secret:
        # Terraform prevents enabling live payments without this credential.
        return os.environ.get("SLACK_SIGNATURE_REQUIRED") != "true"
    headers = {key.lower(): value for key, value in (event.get("headers") or {}).items()}
    timestamp = headers.get("x-slack-request-timestamp", "")
    try:
        if abs(time.time() - int(timestamp)) > 300:
            return False
        body = _decode_body(event)
    except (ValueError, TypeError):
        return False
    base = f"v0:{timestamp}:{body}".encode("utf-8")
    signature = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, headers.get("x-slack-signature", ""))


def _handle_slash_command(event):
    """Slack slash-command payload posted to the /ai-slop route."""
    body = _decode_body(event)
    params = dict(urllib.parse.parse_qsl(body))
    prompt = params.get("text", "").strip()
    if prompt.strip() in ("-h", "--help", "help"):
        return _json_response(HELP_TEXT)
    if any(_normalize_flag_token(token) == "--defaults" for token in prompt.split()):
        return _open_defaults_form(params)
    if (not prompt or prompt in ("-i", "-v") or _normalize_flag_token(prompt) in ("-gif", "--gif")
            or _is_upload_request(prompt)
            or any(_normalize_flag_token(token) == "--modal" for token in prompt.split())):
        if not params.get("trigger_id"):
            return _json_response("Slack did not include a trigger_id; run /slop-bot again to open the form.")
        options = generation_modal.command_options(prompt, _normalize_flag_token)
        saved, notice = _saved_defaults(params.get("user_name", ""))
        _slack_api_post("views.open", {
            "trigger_id": params["trigger_id"],
            "view": generation_modal.initial_view(params, options, saved=saved, notice=notice),
        })
        return _json_payload({})
    user = params["user_name"]
    print("DISPATCH COMMAND: " + prompt + " " + user)

    message = {
        "response_url": params["response_url"],
        "channel_id": params.get("channel_id", ""),
        "channel_name": params.get("channel_name", ""),
        "prompt": prompt,
        "user": user,
        "source": "slash",
    }
    _publish(message)
    return _json_response(f'Processing prompt "{prompt}"...')


def _saved_defaults(user: str) -> tuple[dict, str]:
    """A user's saved defaults for the generation form, with a notice when they can't be read."""
    try:
        return user_defaults.load(user), ""
    except RuntimeError:
        # The form shows every value it will submit, so service defaults are safe here.
        traceback.print_exc()
        return {}, "Your saved defaults could not be loaded, so this form shows service defaults."


def _open_defaults_form(params):
    """Show the user's saved defaults in a form that saves directly from dispatch."""
    if not user_defaults.is_enabled():
        return _json_response("Personal defaults are not set up for this slop-bot deployment.")
    if not params.get("trigger_id"):
        return _json_response("Slack did not include a trigger_id; run /slop-bot --defaults again.")
    user = params.get("user_name", "")
    try:
        saved = user_defaults.load(user)
    except RuntimeError:
        # Saving a form opened without them would erase the user's saved defaults.
        traceback.print_exc()
        return _json_response("Could not load your defaults. Please run /slop-bot --defaults again.")
    _slack_api_post("views.open", {
        "trigger_id": params["trigger_id"],
        "view": generation_modal.defaults_view(user, saved),
    })
    return _json_payload({})


def _handle_defaults_submission(view):
    """Save the defaults form, keeping it open with an error if validation or the write fails."""
    errors, user, saved = generation_modal.defaults_submission(view)
    if not errors:
        try:
            user_defaults.save(user, saved)
        except Exception:  # pylint: disable=broad-except
            traceback.print_exc()
            first_input = next(block["block_id"] for block in view["blocks"] if block["type"] == "input")
            errors = {first_input: "Could not save your defaults. Please try Save again."}
    if errors:
        return _json_payload({"response_action": "errors", "errors": errors})
    return _json_payload({"response_action": "update", "view": generation_modal.defaults_saved_view(saved)})


def _handle_interaction(event):
    """Slack interactivity endpoint. Handles upload modal submissions."""
    body = _decode_body(event)
    params = dict(urllib.parse.parse_qsl(body))
    raw_payload = params.get("payload", "")
    if not raw_payload:
        return _json_response("missing interaction payload")

    payload = json.loads(raw_payload)
    shortcut_source = MESSAGE_SHORTCUT_SOURCES.get(payload.get("callback_id"))
    if payload.get("type") == "message_action" and shortcut_source:
        _publish({
            "source": shortcut_source,
            "slack_message": payload.get("message") or {},
            "response_url": payload["response_url"],
            "team_domain": (payload.get("team") or {}).get("domain", ""),
        })
        return _json_payload({})
    if payload.get("type") == "block_actions":
        return _handle_block_action(payload)
    if payload.get("type") != "view_submission":
        return _json_payload({})
    view = payload.get("view") or {}
    if view.get("callback_id") == "ai_slop_continue":
        return _handle_continue_submission(payload, view)
    if view.get("callback_id") == generation_modal.DEFAULTS_CALLBACK_ID:
        return _handle_defaults_submission(view)
    if view.get("callback_id") == generation_modal.CALLBACK_ID:
        errors, message = generation_modal.submission(view, payload.get("response_urls"))
        if errors:
            return _json_payload({"response_action": "errors", "errors": errors})
        try:
            _publish(message)
        except Exception:  # pylint: disable=broad-except
            # Keep the filled form open if queueing fails; closing would lose it.
            traceback.print_exc()
            return _json_payload({"response_action": "errors", "errors": {
                "prompt_block": "Could not queue generation. Please try Generate again.",
            }})
        return _json_payload({})
    if view.get("callback_id") != "ai_slop_upload":
        return _json_payload({})

    errors, message = _message_from_upload_submission(view)
    if errors:
        return _json_payload({"response_action": "errors", "errors": errors})
    _publish(message)
    return _json_payload({})


def _handle_block_action(payload: dict):
    """Update the upload modal when a stateful select changes."""
    for action in payload.get("actions") or []:
        if action.get("action_id") == "conversation_continue":
            _open_continue_modal(payload, action.get("value") or "")
            return _json_payload({})
        if action.get("action_id") == "generation_retry":
            _open_retry_form(payload, action.get("value") or "")
            return _json_payload({})
        if action.get("action_id") in ("hall_of_fame_add", "hall_of_fame_remove"):
            key = hall_of_fame.validate_key(action.get("value"))
            _publish({
                "source": "hall_of_fame",
                "media_key": key,
                "featured": action["action_id"] == "hall_of_fame_add",
                "response_url": payload["response_url"],
            })
            return _json_payload({})
    view = payload.get("view") or {}
    if view.get("callback_id") == generation_modal.CALLBACK_ID:
        request = {
            "view_id": view["id"],
            "view": generation_modal.updated_view(view, payload.get("actions") or []),
        }
        if view.get("hash"):
            request["hash"] = view["hash"]
        _slack_api_post("views.update", request)
        return _json_payload({})
    if view.get("callback_id") != "ai_slop_upload":
        return _json_payload({})
    actions = payload.get("actions") or []
    action = next(
        (item for item in actions if item.get("action_id") == "video_op"),
        None,
    )
    if action is None:
        return _json_payload({})

    metadata = json.loads(view.get("private_metadata") or "{}")
    if metadata.get("mode") != "video":
        return _json_payload({})

    state = (view.get("state") or {}).get("values") or {}
    upload_options = {
        "mode": "video",
        "prompt": (_state_value(state, "prompt_block", "prompt").get("value") or ""),
        "backend": _selected_value(_state_value(state, "backend_block", "backend")),
        "duration": (_state_value(state, "duration_block", "duration").get("value") or ""),
        "video_op": _selected_value(action) or "generate",
        "video_url": (
            _state_value(state, "video_url_block", "video_url").get("value") or ""
        ),
        "reference_role": _selected_value(
            _state_value(state, "reference_role_block", "reference_role")
        ),
        "voices": _selected_values(_state_value(state, "voices_block", "voices")),
    }
    request = {
        "view_id": view.get("id"),
        "view": _upload_view(metadata, upload_options),
    }
    if view.get("hash"):
        request["hash"] = view["hash"]
    _slack_api_post("views.update", request)
    return _json_payload({})


def _handle_event(event):
    """Slack Events API. Handles url_verification and link_shared."""
    body = _decode_body(event)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return _json_response("invalid event body")

    event_type = payload.get("type")
    if event_type == "url_verification":
        return {
            "statusCode": "200",
            "body": json.dumps({"challenge": payload.get("challenge", "")}),
            "headers": {"Content-Type": "application/json"},
        }

    if event_type != "event_callback":
        return _json_response("ok")

    inner = payload.get("event") or {}
    if inner.get("type") == "link_shared":
        return _handle_link_shared(inner)
    return _json_response("ok")


def _open_retry_form(payload: dict, retry_id: str):
    """Reopen a failed request's form, filled in, so the user can edit and resend it."""
    user = (payload.get("user") or {}).get("username") or (payload.get("user") or {}).get("name") or ""
    try:
        request = retries.load(retry_id, user)
        notice = "" if request else "That request is no longer available, so this form starts empty."
    except RuntimeError:
        traceback.print_exc()
        request, notice = None, "Your last request could not be loaded, so this form starts empty."
    if request and request.get("source") == "conversation":
        _open_continue_modal(payload, request.get("conversation_id", ""), prompt=request.get("prompt", ""),
                             pick_conversation=True)
        return
    options, retry_notice = (generation_modal.retry_options(request, _normalize_flag_token)
                             if request else ({}, ""))
    saved, defaults_notice = _saved_defaults(user)
    channel = payload.get("channel") or {}
    # The Retry button is on a private message, so its response_url can only post
    # privately. With no response_url, the form asks where to post instead.
    params = {"response_url": "", "channel_id": channel.get("id", ""),
              "channel_name": channel.get("name", ""), "user_name": user}
    try:
        view = generation_modal.initial_view(
            params, options, saved=saved, notice=" ".join(filter(None, (notice, retry_notice, defaults_notice))),
        )
    except ValueError as exc:
        # A setting the form can't show, such as an unknown -b; keep the prompt and explain.
        view = generation_modal.initial_view(
            params, {key: options[key] for key in ("mode", "prompt") if key in options}, saved=saved,
            notice=" ".join(filter(None, (f"Some settings could not be restored. {exc}",
                                          retry_notice, defaults_notice))),
        )
    _slack_api_post("views.open", {"trigger_id": payload["trigger_id"], "view": view})


def _open_continue_modal(payload: dict, conversation_id: str, prompt: str = "", *,
                         pick_conversation: bool = False):
    """Open the follow-up prompt modal for a Continue button click, or a Retry of a failed turn."""
    channel = payload.get("channel") or {}
    metadata = {
        "conversation_id": conversation_id,
        # The Continue button's response_url posts the reply into the same
        # channel, so no bot invite or chat.postMessage is needed. A Retry
        # button's can only post privately, so that form asks where to post.
        "response_url": "" if pick_conversation else payload["response_url"],
        "channel_id": channel.get("id", ""),
        "channel_name": channel.get("name", ""),
        "opened_at": int(time.time()),
    }
    _slack_api_post("views.open", {
        "trigger_id": payload["trigger_id"],
        "view": _continue_view(metadata, prompt),
    })


def _continue_view(metadata: dict, prompt: str = "") -> dict:
    blocks = [{
        "type": "input",
        "block_id": "prompt_block",
        "label": {"type": "plain_text", "text": "Follow-up"},
        "element": _plain_text_input("prompt", initial_value=prompt, multiline=True),
    }]
    if not metadata["response_url"]:
        blocks.append(generation_modal.conversation_picker(metadata["channel_id"]))
    return {
        "type": "modal",
        "callback_id": "ai_slop_continue",
        "private_metadata": json.dumps(metadata),
        "title": {"type": "plain_text", "text": "Continue"},
        "submit": {"type": "plain_text", "text": "Send"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": blocks,
    }


def _handle_continue_submission(payload: dict, view: dict):
    """Publish one conversation turn from the Continue modal."""
    metadata = json.loads(view.get("private_metadata") or "{}")
    state = (view.get("state") or {}).get("values") or {}
    prompt = (_state_value(state, "prompt_block", "prompt").get("value") or "").strip()
    if not prompt:
        return _json_payload({"response_action": "errors", "errors": {"prompt_block": "Enter a prompt."}})
    response_url, channel_id = metadata.get("response_url", ""), metadata.get("channel_id", "")
    if not response_url:
        # A form reopened by Retry gets its response_url with the submission, so it doesn't expire.
        delivery = generation_modal.picked_destination(payload.get("response_urls"))
        if not delivery:
            return _json_payload({"response_action": "errors", "errors": {
                generation_modal.POST_TO_BLOCK: "Choose where to post the reply.",
            }})
        response_url, channel_id = delivery
    elif time.time() - int(metadata.get("opened_at") or 0) > CONTINUE_MODAL_MAX_AGE_SECONDS:
        return _json_payload({"response_action": "errors", "errors": {
            "prompt_block": "This form has expired. Close it and click Continue again.",
        }})
    user = payload.get("user") or {}
    _publish({
        "source": "conversation",
        "conversation_id": metadata.get("conversation_id", ""),
        "prompt": prompt,
        # `username` is the same handle slash commands deliver as user_name, so
        # balances and usage line up. Signatures are verified before routing.
        "user": user.get("username") or user.get("name") or "",
        "response_url": response_url,
        "channel_id": channel_id,
        "channel_name": metadata.get("channel_name", "") if channel_id == metadata.get("channel_id") else "",
    })
    return _json_payload({})


def _handle_link_shared(event: dict):
    """Queue previews for gallery links; Slack wants this ack before chat.unfurl."""
    links = []
    for link in event.get("links") or []:
        url = link.get("url") or ""
        try:
            hall_of_fame.key_from_url(url)
        except ValueError:
            continue
        links.append(url)
    if links:
        _publish({
            "source": "link_shared",
            "unfurl_id": event.get("unfurl_id", ""),
            "unfurl_source": event.get("source", ""),
            "channel": event.get("channel", ""),
            "message_ts": event.get("message_ts", ""),
            "links": links,
        })
    return _json_response("ok")


def _decode_body(event) -> str:
    body = event.get("body") or ""
    if event.get("isBase64Encoded", False):
        body = base64.b64decode(body).decode("utf-8")
    return body


def _publish(message: dict):
    response = boto3.client("sns").publish(
        TopicArn=os.environ["AI_SLOP_SNS_TOPIC"],
        Message=json.dumps({"default": json.dumps(message)}),
        MessageStructure="json",
    )
    print("SNS PUBLISH: " + str(response))


def _json_response(message: str):
    """Generate a full HTTP JSON response."""
    return _json_payload({"text": message})


def _json_payload(payload: dict):
    """Return Slack JSON, or an empty acknowledgment when there is no payload."""
    return {
        "statusCode": "200",
        # Slack can display a slash command's literal '{}' response as a
        # message. Acknowledge modal opens and interactions with no body.
        "body": json.dumps(payload) if payload else "",
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
    }


def _is_upload_request(prompt: str) -> bool:
    tokens = prompt.split()
    return any(_normalize_flag_token(token) == "--upload" for token in tokens) or _has_bare_image_edit(tokens)


def _has_bare_image_edit(tokens: list[str]) -> bool:
    for i, token in enumerate(tokens):
        if _normalize_flag_token(token) != "--edit":
            continue
        if i + 1 >= len(tokens):
            return True
        if not _looks_like_url(tokens[i + 1]):
            return True
    return False


def _looks_like_url(token: str) -> bool:
    value = token.strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1]
    if "|" in value:
        value = value.split("|", 1)[0]
    parsed = urllib.parse.urlparse(value)
    return parsed.scheme in ("http", "https")


# Compatibility for upload forms already open when the unified form is deployed.
def _upload_view(metadata: dict, upload_options: dict) -> dict:
    """Build the Slack modal view for the current upload options."""
    mode = metadata.get("mode", upload_options.get("mode", "image"))
    return {
        "type": "modal",
        "callback_id": "ai_slop_upload",
        "private_metadata": json.dumps(metadata),
        "title": {"type": "plain_text", "text": "slop-bot"},
        "submit": {"type": "plain_text", "text": "Generate"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": _upload_blocks({**upload_options, "mode": mode}),
    }


def _upload_blocks(upload_options: dict) -> list[dict]:
    """Build upload modal blocks for the current mode and video operation."""
    mode = upload_options["mode"]
    blocks = [
        {
            "type": "input",
            "block_id": "prompt_block",
            "label": {"type": "plain_text", "text": "Prompt"},
            "element": _plain_text_input(
                "prompt",
                initial_value=upload_options.get("prompt", ""),
                multiline=True,
            ),
        },
        {
            "type": "input",
            "block_id": "backend_block",
            "label": {"type": "plain_text", "text": "Backend"},
            "element": _backend_select(mode, upload_options.get("backend", "")),
        },
    ]
    if mode == "video":
        video_op = upload_options.get("video_op") or "generate"
        video_op = video_op if video_op in ("generate", "edit", "extend") else "generate"
        blocks.extend([
            {
                "type": "input",
                "block_id": "video_op_block",
                "dispatch_action": True,
                "label": {"type": "plain_text", "text": "Video operation"},
                "element": {
                    "type": "static_select",
                    "action_id": "video_op",
                    "options": [
                        _option("Generate", "generate"),
                        _option("Edit", "edit"),
                        _option("Extend", "extend"),
                    ],
                    "initial_option": _option(
                        {
                            "generate": "Generate",
                            "edit": "Edit",
                            "extend": "Extend",
                        }[video_op],
                        video_op,
                    ),
                },
            },
        ])
        if video_op in ("edit", "extend"):
            blocks.extend([
                {
                    "type": "input",
                    "block_id": "video_url_block",
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Source video URL"},
                    "element": _plain_text_input(
                        "video_url",
                        initial_value=upload_options.get("video_url", ""),
                    ),
                },
                {
                    "type": "input",
                    "block_id": "source_video_block",
                    "optional": True,
                    "label": {"type": "plain_text", "text": "Source video upload"},
                    "element": {
                        "type": "file_input",
                        "action_id": "source_video",
                        "filetypes": ["mp4", "mov", "webm"],
                        "max_files": 1,
                    },
                },
            ])
        blocks.append(
            {
                "type": "input",
                "optional": True,
                "block_id": "duration_block",
                "label": {"type": "plain_text", "text": "Duration"},
                "element": _plain_text_input(
                    "duration",
                    initial_value=upload_options.get("duration", ""),
                    placeholder="10",
                ),
            }
        )
        if video_op == "generate":
            reference_role = upload_options.get("reference_role") or "start"
            reference_role = (
                reference_role
                if reference_role in ("start", "reference")
                else "start"
            )
            blocks.append(_voice_block(upload_options.get("voices") or []))
            blocks.append({
                "type": "input",
                "block_id": "reference_role_block",
                "label": {"type": "plain_text", "text": "Image role"},
                "element": {
                    "type": "static_select",
                    "action_id": "reference_role",
                    "options": [
                        _option("Start frame", "start"),
                        _option("Loose reference", "reference"),
                    ],
                    "initial_option": _option(
                        "Start frame" if reference_role == "start" else "Loose reference",
                        reference_role,
                    ),
                },
            })
    if mode == "video" and upload_options.get("video_op") in ("edit", "extend"):
        return blocks

    files_block = {
        "type": "input",
        "block_id": "files_block",
        "label": {
            "type": "plain_text",
            "text": "Reference images" if mode == "image" else "Reference images / start frame",
        },
        "element": {
            "type": "file_input",
            "action_id": "files",
            "filetypes": ["jpg", "jpeg", "png", "webp"],
            "max_files": 7 if mode == "video" else 3,
        },
    }
    if mode == "video":
        files_block["optional"] = True
    blocks.append(files_block)
    return blocks


def _voice_option(voice: str) -> dict:
    """Label a voice with xAI's gender tag, since 28 bare names are hard to pick from."""
    return _option(f"{voice.title()} ({PRESET_VOICES[voice]})", voice)


def _voice_block(selected: list) -> dict:
    """Optional voice picker for reference-to-video narration."""
    chosen = [voice for voice in selected if voice in PRESET_VOICES][:MAX_VOICES]
    element = {
        "type": "multi_static_select",
        "action_id": "voices",
        "max_selected_items": MAX_VOICES,
        "placeholder": {"type": "plain_text", "text": "No voice"},
        "options": [_voice_option(voice) for voice in PRESET_VOICES],
    }
    if chosen:
        element["initial_options"] = [_voice_option(voice) for voice in chosen]
    return {
        "type": "input",
        "optional": True,
        "block_id": "voices_block",
        "label": {"type": "plain_text", "text": "Voices"},
        "element": element,
    }


def _plain_text_input(action_id: str, *, initial_value: str = "",
                      multiline: bool = False, placeholder: str = "") -> dict:
    element = {"type": "plain_text_input", "action_id": action_id}
    if initial_value:
        element["initial_value"] = initial_value
    if multiline:
        element["multiline"] = True
    if placeholder:
        element["placeholder"] = {"type": "plain_text", "text": placeholder}
    return element


def _backend_select(mode: str, selected: str) -> dict:
    backends = ["grok", "gemini", "openai"] if mode == "image" else ["grok", "gemini"]
    selected = selected if selected in backends else backends[0]
    return {
        "type": "static_select",
        "action_id": "backend",
        "options": [_option(name, name) for name in backends],
        "initial_option": _option(selected, selected),
    }


def _option(label: str, value: str) -> dict:
    return {"text": {"type": "plain_text", "text": label}, "value": value}


def _slack_api_post(method: str, payload: dict):
    token = os.environ["SLACK_BOT_TOKEN"]
    request = urllib.request.Request(
        f"https://slack.com/api/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:  # nosec B310
        data = json.loads(response.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(f"Slack {method} failed: {data.get('error')}")


def _message_from_upload_submission(view: dict) -> tuple[dict, dict | None]:
    metadata = json.loads(view.get("private_metadata") or "{}")
    state = (view.get("state") or {}).get("values") or {}
    mode = metadata.get("mode", "image")
    prompt = (_state_value(state, "prompt_block", "prompt").get("value") or "").strip()
    backend = _selected_value(_state_value(state, "backend_block", "backend"))
    duration = (_state_value(state, "duration_block", "duration").get("value") or "").strip()
    resolution = (metadata.get("resolution") or "").strip()
    video_op = _selected_value(_state_value(state, "video_op_block", "video_op"))
    video_url = (_state_value(state, "video_url_block", "video_url").get("value") or "").strip()
    source_video_refs = _file_refs(_state_value(state, "source_video_block", "source_video"))
    role = _selected_value(_state_value(state, "reference_role_block", "reference_role"))
    voices = _selected_values(_state_value(state, "voices_block", "voices"))[:MAX_VOICES]
    file_refs = _file_refs(_state_value(state, "files_block", "files"))
    is_video_source_op = mode == "video" and video_op in ("edit", "extend")

    errors = {}
    if not prompt:
        errors["prompt_block"] = "Enter a prompt."
    has_video_url = bool(video_url) and _looks_like_url(video_url)
    if is_video_source_op and video_url and not has_video_url:
        errors["video_url_block"] = "Enter an http or https source video URL."
    if is_video_source_op and has_video_url and source_video_refs:
        errors["source_video_block"] = "Use either a source video URL or an upload, not both."
    if is_video_source_op and not has_video_url and not source_video_refs:
        errors["source_video_block"] = "Upload a source video or enter a source video URL."
    if is_video_source_op and file_refs:
        errors["files_block"] = "Reference images cannot be used with video edit/extend."
    if not is_video_source_op and source_video_refs:
        errors["source_video_block"] = "Choose Edit or Extend to use a source video."
    if not file_refs and not is_video_source_op:
        errors["files_block"] = "Upload at least one image."
    if mode == "video" and not is_video_source_op and role == "start" and len(file_refs) > 1:
        errors["files_block"] = "Start-frame video accepts exactly one image."
    if voices and backend == "gemini":
        errors["voices_block"] = "Voices are only supported on the grok backend."
    if resolution and backend == "gemini":
        errors["backend_block"] = "-r is only supported on the grok backend."
    if resolution and is_video_source_op:
        errors["video_op_block"] = "-r cannot be combined with Edit or Extend."
    if duration:
        try:
            int(duration)
        except ValueError:
            errors["duration_block"] = "Duration must be a whole number."
    if errors:
        return errors, None

    command_parts = ["-i" if mode == "image" else "-v"]
    if duration and mode == "video":
        command_parts.append(duration)
    if resolution and mode == "video":
        command_parts.extend(["-r", resolution])
    if backend:
        command_parts.extend(["-b", backend])
    for voice in voices:
        command_parts.extend(["--voice", voice])
    if is_video_source_op:
        source_video = None
        if has_video_url:
            command_parts.extend([
                "--edit-video" if video_op == "edit" else "--extend-video",
                video_url,
                prompt,
            ])
        else:
            command_parts.append(prompt)
            source_video = {**source_video_refs[0], "role": video_op}
        return {}, {
            "response_url": metadata.get("response_url", ""),
            "channel_id": metadata.get("channel_id", ""),
            "channel_name": metadata.get("channel_name", ""),
            "prompt": " ".join(command_parts),
            "user": metadata.get("user", ""),
            "source": "slash",
            "reference_images": [],
            "source_video": source_video,
        }
    command_parts.append(prompt)
    reference_role = "edit" if mode == "image" else (role or "start")
    references = [
        {
            **file_ref,
            "role": reference_role,
        }
        for file_ref in file_refs
    ]
    return {}, {
        "response_url": metadata.get("response_url", ""),
        "channel_id": metadata.get("channel_id", ""),
        "channel_name": metadata.get("channel_name", ""),
        "prompt": " ".join(command_parts),
        "user": metadata.get("user", ""),
        "source": "slash",
        "reference_images": references,
    }


def _state_value(state: dict, block_id: str, action_id: str) -> dict:
    return ((state.get(block_id) or {}).get(action_id) or {})


def _selected_value(value: dict) -> str:
    return ((value.get("selected_option") or {}).get("value") or "")


def _selected_values(value: dict) -> list[str]:
    return [
        option.get("value", "")
        for option in (value.get("selected_options") or [])
        if option.get("value")
    ]


def _file_ids(value: dict) -> list[str]:
    return [ref["value"] for ref in _file_refs(value)]


def _file_refs(value: dict) -> list[dict]:
    files = value.get("files") or []
    refs = []
    for file_obj in files:
        if isinstance(file_obj, str):
            refs.append({"source": "slack_file", "value": file_obj})
        elif file_obj.get("id"):
            ref = {"source": "slack_file", "value": file_obj["id"]}
            if file_obj.get("mimetype"):
                ref["mime_type"] = file_obj["mimetype"]
            filename = file_obj.get("name") or file_obj.get("title")
            if filename:
                ref["filename"] = filename
            refs.append(ref)
    return refs
