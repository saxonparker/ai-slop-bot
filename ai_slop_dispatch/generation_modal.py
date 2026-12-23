"""Unified Slack generation form and the per-user defaults form.

Only stdlib dependencies belong in dispatch. The prompt stays in a stable Slack
input. Compact private metadata retains each mode's settings and uploaded file
IDs across view updates. File inputs cannot be prefilled, so retained uploads
are shown as removable selections instead. Settings start from the user's saved
defaults (user_defaults), then the service defaults.
"""

import copy
import json
import re
import time
import urllib.parse

import user_defaults


CALLBACK_ID = "ai_slop_generate"
DEFAULTS_CALLBACK_ID = "ai_slop_defaults"
MAX_AGE_SECONDS = 25 * 60
POST_TO_BLOCK = "post_to_block"
BACKENDS = {
    "text": {"openai": "OpenAI", "grok": "Grok", "anthropic": "Claude", "gemini": "Gemini"},
    "image": {"grok": "Grok", "gemini": "Gemini", "openai": "OpenAI"},
    "video": {"grok": "Grok", "gemini": "Gemini / Veo"},
}
IMAGE_FORMATS = {"still": "Still image", "gif": "Animated GIF"}
GIF_DURATIONS = {"1": "1 second", **{str(seconds): f"{seconds} seconds" for seconds in range(2, 7)}}
SEARCH_MODES = {"auto": "Auto", "required": "Required", "off": "Off"}
RESOLUTIONS = {
    "480p": "480p — $0.08 / second", "720p": "720p — $0.14 / second",
    "1080p": "1080p — $0.25 / second",
}
PRESET_VOICES = {
    "altair": "M", "ara": "F", "atlas": "M", "aurora": "F",
    "carina": "F", "castor": "M", "celeste": "F", "cosmo": "M",
    "eve": "F", "helios": "M", "helix": "M", "iris": "F",
    "kepler": "M", "leo": "M", "liora": "F", "lumen": "M",
    "luna": "F", "lux": "M", "naksh": "M", "orion": "M",
    "perseus": "M", "rex": "M", "rigel": "M", "sal": "M",
    "sirius": "M", "ursa": "F", "zagan": "M", "zenith": "M",
}
FIELDS = {
    "backend", "output", "search", "potato", "image_op", "image_format", "gif_duration", "video_op",
    "duration", "resolution", "role", "urls", "video_url", "voices", "custom_voices",
}


def _plain(text):
    return {"type": "plain_text", "text": text}


def _option(value, label):
    return {"text": _plain(label), "value": str(value)}


def _select(action, options, selected):
    choices = [_option(value, label) for value, label in options.items()]
    return {
        "type": "static_select", "action_id": action, "options": choices,
        "initial_option": next(option for option in choices if option["value"] == str(selected)),
    }


def _text(action, value="", *, multiline=False, max_length=3000):
    element = {
        "type": "plain_text_input", "action_id": action,
        "multiline": multiline, "max_length": max_length,
    }
    if value:
        element["initial_value"] = value
    return element


def _input(mode, action, label, element, *, optional=False, dynamic=False, suffix=""):
    # pylint: disable=too-many-arguments
    return {
        "type": "input", "block_id": f"{mode}_{action}{suffix}_block",
        "label": _plain(label), "optional": optional,
        "dispatch_action": dynamic, "element": element,
    }


def _note(text):
    return {"type": "context", "elements": [_plain(text)]}


def conversation_picker(channel_id):
    """Ask where a form opened from a Retry button posts its result.

    A Retry button sits on a private message, and Slack keeps every reply to
    that click's response_url private too. This picker makes Slack send a
    response_url for the chosen conversation when the form is submitted.
    """
    element = {"type": "conversations_select", "action_id": "post_to",
               "default_to_current_conversation": True, "response_url_enabled": True}
    if channel_id:
        element["initial_conversation"] = channel_id
    return {"type": "input", "block_id": POST_TO_BLOCK, "label": _plain("Post to"), "element": element}


def picked_destination(response_urls):
    """The (response_url, channel_id) Slack sent for the conversation picker, or None."""
    for entry in response_urls or []:
        if entry.get("block_id") == POST_TO_BLOCK and entry.get("response_url"):
            return entry["response_url"], entry.get("channel_id", "")
    return None


def _duration(backend, saved):
    """A provider's default video length: the user's saved default, then the service's."""
    return user_defaults.resolve(f"{'gemini' if backend == 'gemini' else 'grok'}_video_duration", saved)


def _defaults(mode, saved=None, backend=None):
    """Starting settings for a mode, from the user's saved defaults, then the service's."""
    saved = saved or {}
    backend = backend or user_defaults.resolve(f"{mode}_backend", saved)
    return {
        "backend": backend, "output": "normal", "search": user_defaults.resolve("text_search", saved),
        "potato": [], "image_op": "generate", "video_op": "generate", "role": "start",
        "image_format": "still", "gif_duration": user_defaults.resolve("gif_duration", saved),
        "duration": _duration(backend, saved), "resolution": user_defaults.resolve("video_resolution", saved),
        "urls": "", "video_url": "", "voices": [], "custom_voices": "",
        "images": [], "videos": [],
    }


def _normalize(mode, draft, saved=None):
    """Adjust controls after changing provider or operation, before rendering."""
    if draft["backend"] not in BACKENDS[mode]:
        draft["backend"] = _defaults(mode, saved)["backend"]
    if mode == "text" and (draft["backend"] == "gemini" or draft["output"] != "normal"):
        draft["search"] = "off"
    if mode == "image" and draft["gif_duration"] not in GIF_DURATIONS:
        draft["gif_duration"] = str(min(max(int(draft["gif_duration"]), 1), 6))
    if mode == "video":
        if draft["backend"] == "gemini":
            draft["video_op"] = "generate"
            draft["role"] = "start"
            durations = (4, 6, 8)
        else:
            durations = range(1, 11 if draft["role"] == "reference" and draft["video_op"] == "generate" else 16)
        try:
            requested = int(draft["duration"])
        except ValueError:
            requested = int(_duration(draft["backend"], saved))
        draft["duration"] = str(min(durations, key=lambda value: abs(value - requested)))


def initial_view(params, options=None, *, saved=None, notice=""):
    """Open a form in the slash command's channel; flag prefills beat saved defaults.

    Without a response_url (a form reopened from a Retry button), the form asks
    where to post, starting from params' channel.
    """
    options = options or {}
    saved = saved or {}
    mode = options.get("mode", "text")
    draft = _defaults(mode, saved, options.get("backend"))
    draft.update({key: value for key, value in options.items() if key in FIELDS and value != ""})
    if draft["backend"] not in BACKENDS[mode]:
        raise ValueError(f"Choose a {mode} provider: {', '.join(BACKENDS[mode])}.")
    if draft["resolution"] not in ("480p", "720p", "1080p"):
        raise ValueError("Use -r with 480, 720, or 1080.")
    if len(draft["voices"]) > 3:
        raise ValueError("Choose at most 3 voices.")
    if len(options.get("prompt", "")) > 3000:
        raise ValueError("The generation form supports prompts up to 3,000 characters.")
    _normalize(mode, draft, saved)
    metadata = {
        "mode": mode, "revision": 0, "opened_at": int(time.time()),
        "context": {key: params.get(key, "") for key in (
            "response_url", "channel_id", "channel_name", "user_name",
        )},
        "drafts": {mode: draft},
    }
    if saved:
        # Types opened later in this form start from the same saved defaults.
        metadata["saved"] = saved
    return build_view(metadata, options.get("prompt", ""), notice=notice)


def build_view(metadata, prompt="", *, notice=""):
    """Render only controls supported by the active mode and provider."""
    mode = metadata["mode"]
    draft = metadata["drafts"][mode]
    backend = draft["backend"]
    buttons = []
    for name in BACKENDS:
        button = {"type": "button", "action_id": f"mode_{name}", "value": name, "text": _plain(name.title())}
        if name == mode:
            button["style"] = "primary"
        buttons.append(button)
    blocks = [{"type": "actions", "block_id": "generation_types", "elements": buttons}]
    if notice:
        blocks.append(_note(notice))
    blocks.extend([
        {"type": "input", "block_id": "prompt_block", "label": _plain("Prompt"),
         "element": _text("prompt", prompt, multiline=True)},
        _input(mode, "backend", "Provider", _select("backend", BACKENDS[mode], backend), dynamic=True),
    ])
    if mode == "text":
        blocks.append(_input(mode, "output", "Response style", _select("output", {
            "normal": "Text", "emoji": "Emoji only", "bufo": "Bufo emojis",
        }, draft["output"]), dynamic=True))
        if backend != "gemini" and draft["output"] == "normal":
            blocks.append(_input(mode, "search", "Web search", _select("search", SEARCH_MODES, draft["search"])))
        else:
            blocks.append(_note("Web search is off for Gemini and emoji responses."))
    elif mode == "image":
        blocks.append(_input(mode, "image_op", "Operation", _select("image_op", {
            "generate": "Generate", "edit": "Edit an image",
        }, draft["image_op"]), dynamic=True))
        blocks.append(_input(mode, "image_format", "Format",
                             _select("image_format", IMAGE_FORMATS, draft["image_format"]), dynamic=True))
        if draft["image_format"] == "gif":
            blocks.append(_input(mode, "gif_duration", "GIF length",
                                 _select("gif_duration", GIF_DURATIONS, draft["gif_duration"])))
            blocks.append(_note("Every GIF has 16 frames and costs the same as one image. "
                                "Shorter GIFs play faster and look smoother."))
        blocks.extend(_image_inputs(metadata, 3))
    else:
        blocks.extend(_video_inputs(metadata))
    if not (mode == "text" and draft["output"] == "bufo"):
        potato = {"type": "checkboxes", "action_id": "potato",
                  "options": [_option("on", "Potato mode (sarcastic and rude)")]}
        if draft["potato"]:
            potato["initial_options"] = potato["options"]
        blocks.append(_input(mode, "potato", "Style", potato, optional=True))
    context = metadata["context"]
    if not context["response_url"]:
        blocks.append(conversation_picker(context.get("post_to") or context["channel_id"]))
    else:
        channel = context.get("channel_name")
        blocks.append(_note(f"Results post to #{channel}." if channel else
                            "Results post to the conversation where you opened this form."))
    return {
        "type": "modal", "callback_id": CALLBACK_ID, "title": _plain("Generate with slop-bot"),
        "submit": _plain("Generate"), "close": _plain("Cancel"),
        "private_metadata": _encode(metadata), "blocks": blocks,
    }


def _encode(metadata):
    encoded = json.dumps(metadata, separators=(",", ":"), ensure_ascii=False)
    if len(encoded) > 3000:
        raise ValueError("This draft is too large to switch settings. "
                         "Shorten the reference URLs or submit the current form.")
    return encoded


def _image_inputs(metadata, limit):
    mode = metadata["mode"]
    draft = metadata["drafts"][mode]
    blocks = [_input(mode, "urls", "Image URLs (one per line)",
                     _text("urls", draft["urls"], multiline=True), optional=True)]
    label = "Reference images / start frame" if mode == "video" else "Reference images"
    blocks.extend(_uploads(metadata, "images", label, ["jpg", "jpeg", "png", "webp"], limit))
    note = f"Use uploads, URLs, or both; at most {limit} image{'s' if limit != 1 else ''} in total."
    if mode == "image" and draft["image_op"] == "edit":
        note += " Editing requires at least one image."
    blocks.append(_note(note))
    return blocks


def _uploads(metadata, kind, label, filetypes, limit):
    mode = metadata["mode"]
    files = metadata["drafts"][mode][kind]
    revision = f"_{metadata['revision']}"
    blocks = []
    if files:
        options = [_option(file["id"], file["name"]) for file in files]
        blocks.append(_input(mode, f"keep_{kind}", f"Keep uploaded {kind}", {
            "type": "multi_static_select", "action_id": f"keep_{kind}",
            "options": options, "initial_options": options,
        }, optional=True, suffix=revision))
    blocks.append(_input(mode, f"upload_{kind}", label, {
        "type": "file_input", "action_id": f"upload_{kind}", "filetypes": filetypes,
        "max_files": limit,
    }, optional=True, suffix=revision))
    return blocks


def _video_inputs(metadata):
    draft = metadata["drafts"]["video"]
    grok = draft["backend"] == "grok"
    operation = draft["video_op"]
    blocks = []
    if grok:
        blocks.append(_input("video", "video_op", "Operation", _select("video_op", {
            "generate": "Generate", "edit": "Edit a video", "extend": "Extend a video",
        }, operation), dynamic=True))
    else:
        blocks.append(_note("Veo generates videos with native audio. An optional image supplies the start frame."))
    durations = ((4, 6, 8) if not grok else
                 range(1, 11 if operation == "generate" and draft["role"] == "reference" else 16))
    suffix = f"_{draft['backend']}_{operation}_{draft['role']}"
    blocks.append(_input("video", "duration", "Duration", _select("duration", {
        str(value): f"{value} seconds" for value in durations
    }, draft["duration"]), suffix=suffix))
    if operation != "generate":
        blocks.append(_input("video", "video_url", "Source video URL",
                             _text("video_url", draft["video_url"]), optional=True))
        blocks.extend(_uploads(metadata, "videos", "Source video upload", ["mp4", "mov", "webm"], 1))
        blocks.append(_note("Supply one source video, using a URL or an upload. "
                            "Resolution follows the source, capped at 720p."))
        return blocks
    if grok:
        blocks.extend([
            _input("video", "resolution", "Resolution", _select("resolution", RESOLUTIONS, draft["resolution"])),
            _input("video", "role", "Use images as", _select("role", {
                "start": "Start frame", "reference": "Loose references",
            }, draft["role"]), dynamic=True),
        ])
    blocks.extend(_image_inputs(metadata, 7 if grok and draft["role"] == "reference" else 1))
    if grok:
        voices = [_option(voice, f"{voice.title()} ({gender})") for voice, gender in PRESET_VOICES.items()]
        element = {"type": "multi_static_select", "action_id": "voices", "options": voices, "max_selected_items": 3}
        selected = [option for option in voices if option["value"] in draft["voices"]]
        if selected:
            element["initial_options"] = selected
        blocks.extend([
            _input("video", "voices", "Voices", element, optional=True),
            _input("video", "custom_voices", "Custom voice IDs (comma separated)",
                   _text("custom_voices", draft["custom_voices"], max_length=100), optional=True),
            _note("Choose up to 3 voices total. Use <AUDIO_0>, <AUDIO_1>, and <AUDIO_2> "
                  "in the prompt to assign speakers. Loose references and voices cap resolution at 720p; "
                  "loose references also cap duration at 10 seconds."),
        ])
    return blocks


def _values(view):
    return {action: value for block in (view.get("state", {}).get("values") or {}).values()
            for action, value in block.items()}


def _capture(view):
    metadata = json.loads(view["private_metadata"])
    mode = metadata["mode"]
    draft = metadata["drafts"][mode]
    values = _values(view)
    for action, value in values.items():
        if action not in FIELDS:
            continue
        if "selected_options" in value:
            draft[action] = [option["value"] for option in value.get("selected_options") or []]
        elif "selected_option" in value:
            if value.get("selected_option"):
                draft[action] = value["selected_option"]["value"]
        else:
            draft[action] = value.get("value") or ""
    for kind in ("images", "videos"):
        retained = draft[kind]
        if f"keep_{kind}" in values:
            keep = {option["value"] for option in values[f"keep_{kind}"].get("selected_options") or []}
            retained = [file for file in retained if file["id"] in keep]
        files = {file["id"]: file for file in retained}
        for file in values.get(f"upload_{kind}", {}).get("files") or []:
            if isinstance(file, str):
                file = {"id": file}
            file_id = file["id"]
            files[file_id] = {"id": file_id, "name": (file.get("name") or file_id)[:75]}
        draft[kind] = list(files.values())
    if "post_to" in values:
        metadata["context"]["post_to"] = values["post_to"].get("selected_conversation") or ""
    return metadata, values.get("prompt", {}).get("value") or ""


def updated_view(view, actions):
    """Capture inputs before switching, retaining drafts without an external store."""
    previous = json.loads(view["private_metadata"])["drafts"]
    metadata, prompt = _capture(view)
    for action in actions:
        if action["action_id"].startswith("mode_") and action.get("value") in BACKENDS:
            metadata["mode"] = action["value"]
    mode = metadata["mode"]
    saved = metadata.get("saved", {})
    draft = metadata["drafts"].setdefault(mode, _defaults(mode, saved))
    old_backend = previous.get(mode, {}).get("backend", draft["backend"])
    if mode == "video" and old_backend != draft["backend"] and draft["duration"] == _duration(old_backend, saved):
        # An untouched duration follows the new provider's default.
        draft["duration"] = _duration(draft["backend"], saved)
    _normalize(mode, draft, saved)
    metadata["revision"] += 1
    try:
        return build_view(metadata, prompt)
    except ValueError as exc:
        # Keep the original form and Slack input IDs when metadata would exceed
        # Slack's limit. Never silently discard a draft or its uploaded files.
        result = copy.deepcopy(view)
        result = {key: result[key] for key in (
            "type", "callback_id", "title", "submit", "close", "private_metadata", "blocks",
        )}
        result["blocks"] = [block for block in result["blocks"] if block.get("block_id") != "draft_notice"]
        note = _note(str(exc))
        note["block_id"] = "draft_notice"
        result["blocks"].insert(1, note)
        # The visible state remains in Slack. Use original metadata until the
        # user shortens the inputs or submits the current form.
        return result


def _url(raw):
    value = raw.strip().removeprefix("<").removesuffix(">")
    value = value.split("|", 1)[0]
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or any(char.isspace() for char in value):
        raise ValueError("Enter an http or https URL with a hostname.")
    return value


def submission(view, response_urls=None):
    """Validate before acknowledging submission; return a structured SNS job.

    response_urls is the submission payload's list, set when the form has a
    conversation picker.
    """
    metadata, prompt = _capture(view)
    context = metadata["context"]
    mode = metadata["mode"]
    draft = metadata["drafts"][mode]
    # Errors must target an input block that is currently visible.
    block_ids = {block["element"]["action_id"]: block["block_id"]
                 for block in view["blocks"] if block["type"] == "input"}
    errors = {}

    def error(action, message):
        errors[block_ids.get(action, "prompt_block")] = message

    if not prompt.strip():
        error("prompt", "Enter a prompt.")
    delivery = (context["response_url"], context["channel_id"])
    if not context["response_url"]:
        # Slack sends this response_url with the submission, so the form doesn't expire.
        delivery = picked_destination(response_urls)
        if not delivery:
            errors[POST_TO_BLOCK] = "Choose where to post the result."
    elif time.time() - metadata["opened_at"] > MAX_AGE_SECONDS:
        error("prompt", "This form expired. Reopen /slop-bot so the result can be delivered.")
    backend = draft["backend"]
    if backend not in BACKENDS[mode]:
        error("backend", "Choose a supported provider.")
    request = {"mode": mode, "backend": backend, "prompt": prompt, "potato": bool(draft["potato"])}
    references = []
    source_video = None
    if mode == "text":
        output = draft["output"]
        search = draft["search"] if backend != "gemini" and output == "normal" else "off"
        if output not in ("normal", "emoji", "bufo") or search not in ("auto", "required", "off"):
            error("output", "Choose a supported response style and search mode.")
        request.update(output=output, search=search, potato=bool(draft["potato"]) and output != "bufo")
    else:
        references, source_video = _validate_media(mode, draft, request, error)
        if mode == "video":
            _validate_video(draft, request, error)
        elif draft["image_format"] == "gif":
            if draft["gif_duration"] not in GIF_DURATIONS:
                error("gif_duration", "Choose one of the listed lengths.")
            else:
                request.update(gif=True, gif_duration=int(draft["gif_duration"]))
        elif draft["image_format"] != "still":
            error("image_format", "Choose a supported format.")
    if errors:
        return errors, None
    response_url, channel_id = delivery
    return {}, {
        "source": "generation_modal", "generation": request,
        "prompt": prompt, "user": context["user_name"],
        "response_url": response_url, "channel_id": channel_id,
        # A conversation picked other than the original has no known name.
        "channel_name": context["channel_name"] if channel_id == context["channel_id"] else "",
        "reference_images": references, "source_video": source_video,
    }


def _validate_media(mode, draft, request, error):
    operation = draft[f"{mode}_op"]
    if operation not in (("generate", "edit") if mode == "image" else ("generate", "edit", "extend")):
        error(f"{mode}_op", "Choose a supported operation.")
    if mode == "video" and draft["backend"] == "gemini" and operation != "generate":
        error("backend", "Video editing and extending require Grok.")
    if mode == "image" or operation == "generate":
        return _image_references(mode, draft, error), None
    source_video = None
    if draft["video_url"].strip():
        try:
            request["video_url"] = _url(draft["video_url"])
        except ValueError as exc:
            error("video_url", str(exc))
    count = len(draft["videos"]) + bool(draft["video_url"].strip())
    if count != 1:
        error("upload_videos", "Supply exactly one source video, using either a URL or an upload.")
    elif draft["videos"]:
        source_video = {"source": "slack_file", "value": draft["videos"][0]["id"], "role": operation}
    request["video_op"] = operation
    return [], source_video


def _image_references(mode, draft, error):
    role = "edit" if mode == "image" else draft["role"]
    if mode == "video" and (role not in ("start", "reference") or draft["backend"] == "gemini" and role != "start"):
        error("role", "Choose a supported image role; Gemini accepts a start frame only.")
    references = []
    for raw in draft["urls"].splitlines():
        if raw.strip():
            try:
                references.append({"source": "url", "value": _url(raw), "role": role})
            except ValueError as exc:
                error("urls", str(exc))
    references.extend({"source": "slack_file", "value": file["id"], "role": role} for file in draft["images"])
    limit = 3 if mode == "image" else 7 if role == "reference" else 1
    if len(references) > limit:
        error("upload_images", f"Use at most {limit} image(s) total, including URLs and retained uploads.")
    if mode == "image" and draft["image_op"] == "edit" and not references:
        error("upload_images", "Upload an image or enter an image URL to edit.")
    return references


def _validate_video(draft, request, error):
    grok = draft["backend"] == "grok"
    generate = draft["video_op"] == "generate"
    durations = (4, 6, 8) if not grok else range(1, 11 if generate and draft["role"] == "reference" else 16)
    try:
        duration = int(draft["duration"])
    except ValueError:
        duration = 0
    if duration not in durations:
        error("duration", "Choose one of the supported durations.")
    request["duration"] = duration
    if grok and generate:
        resolution = draft["resolution"]
        if resolution not in ("480p", "720p", "1080p"):
            error("resolution", "Choose 480p, 720p, or 1080p.")
        request["resolution"] = resolution
        voices = draft["voices"] + [value.lower() for value in
                                    re.split(r"[,\s]+", draft["custom_voices"].strip()) if value]
        voices = list(dict.fromkeys(voices))
        if len(voices) > 3 or any(not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", voice) for voice in voices):
            error("custom_voices", "Use at most 3 voice IDs total, "
                  "containing letters, digits, underscores, or hyphens.")
        request["voices"] = voices


def command_options(prompt, normalize_flag):
    """Read generation flags for prefills without treating prompt words as UI state."""
    # This mirrors the command grammar; each branch consumes a distinct flag.
    # pylint: disable=too-many-branches
    options = {"mode": "text", "prompt": ""}
    tokens = prompt.split()
    words, urls, voices = [], [], []
    index = 0
    value_flags = {"-b": "backend", "-r": "resolution", "--resolution": "resolution"}
    while index < len(tokens):
        token = tokens[index]
        flag = normalize_flag(token)
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        if flag in ("--modal", "--upload"):
            pass
        elif flag == "-i":
            options["mode"] = "image"
        elif flag in ("-gif", "--gif"):
            options.update(mode="image", image_format="gif")
            if following.isdecimal():
                options["gif_duration"] = following
                index += 1
        elif flag == "-v":
            options["mode"] = "video"
            if following.isdigit():
                options["duration"] = following
                index += 1
        elif flag in value_flags and following:
            options[value_flags[flag]] = following.lower()
            index += 1
        elif flag in ("--edit", "--ref", "--start"):
            if flag == "--edit":
                options.update(mode="image", image_op="edit")
            if flag in ("--ref", "--start"):
                options["role"] = "reference" if flag == "--ref" else "start"
            if following.startswith(("http://", "https://", "<http://", "<https://")):
                urls.append(following)
                index += 1
        elif flag in ("--edit-video", "--extend-video"):
            options.update(mode="video", video_op="edit" if flag == "--edit-video" else "extend")
            if following.startswith(("http://", "https://", "<http://", "<https://")):
                options["video_url"] = following
                index += 1
        elif flag == "--voice" and following:
            voices.append(following.lower())
            index += 1
        elif flag in ("-s", "--search", "-t", "--no-search"):
            options["search"] = "required" if flag in ("-s", "--search") else "off"
        elif flag in ("-e", "-bufo", "--bufo"):
            options["output"] = "emoji" if flag == "-e" else "bufo"
        elif flag == "-p":
            options["potato"] = ["on"]
        else:
            words.append(token)
        index += 1
    options.update(prompt=" ".join(words), urls="\n".join(urls),
                   voices=[voice for voice in voices if voice in PRESET_VOICES],
                   custom_voices=", ".join(voice for voice in voices if voice not in PRESET_VOICES))
    if options.get("resolution", "") in ("480", "720", "1080"):
        options["resolution"] += "p"
    return options


def retry_options(request, normalize_flag):
    """Prefill options and a notice that reopen a failed request's form.

    Slack deletes uploads once the bot reads them and file inputs cannot be
    prefilled, so uploaded files must be added again.
    """
    references = request.get("reference_images") or []
    if request.get("source") == "generation_modal":
        options = _generation_options(request["generation"], references)
    else:
        options = command_options(request.get("prompt", ""), normalize_flag)
    notices = []
    uploads = sum(reference.get("source") == "slack_file" for reference in references)
    uploads += (request.get("source_video") or {}).get("source") == "slack_file"
    if uploads:
        notices.append(f"Add your {uploads} uploaded file{'s' if uploads != 1 else ''} again; "
                       "uploads can't be carried over.")
    if len(options["prompt"]) > 3000:
        options["prompt"] = options["prompt"][:3000]
        notices.append("Your prompt was shortened to the form's 3,000-character limit.")
    return options, " ".join(notices)


def _generation_options(generation, references):
    """Form settings that produce a structured request the form submitted."""
    mode = generation["mode"]
    options = {"mode": mode, "prompt": generation["prompt"], "backend": generation["backend"],
               "potato": ["on"] if generation.get("potato") else []}
    if mode == "text":
        options["output"] = generation.get("output", "normal")
        if options["output"] == "normal" and generation["backend"] != "gemini":
            # Otherwise search was forced off; leave the saved default for the form.
            options["search"] = generation.get("search", "auto")
        return options
    options["urls"] = "\n".join(reference["value"] for reference in references if reference["source"] == "url")
    if mode == "image":
        options["image_op"] = "edit" if references else "generate"
        if generation.get("gif"):
            options.update(image_format="gif", gif_duration=str(generation["gif_duration"]))
        return options
    voices = generation.get("voices") or []
    options.update(
        video_op=generation.get("video_op") or "generate", duration=str(generation.get("duration") or ""),
        resolution=generation.get("resolution") or "", video_url=generation.get("video_url") or "",
        voices=[voice for voice in voices if voice in PRESET_VOICES],
        custom_voices=", ".join(voice for voice in voices if voice not in PRESET_VOICES),
    )
    if references:
        options["role"] = references[0]["role"]
    return options


SERVICE_DEFAULT = "service"
# Defaults form sections: (heading, note, ((saved setting, label, choices), ...)).
DEFAULT_SECTIONS = (
    ("Text", "Web search is off for Gemini, emoji, and Bufo replies.", (
        ("text_backend", "Provider", BACKENDS["text"]),
        ("text_search", "Web search", SEARCH_MODES),
    )),
    ("Image", "", (
        ("image_backend", "Provider", BACKENDS["image"]),
        ("gif_duration", "GIF length", GIF_DURATIONS),
    )),
    ("Video", "Each duration applies to its provider. Grok resolution applies to new videos; "
              "references and voices cap it at 720p, and loose references cap duration at 10 seconds.", (
        ("video_backend", "Provider", BACKENDS["video"]),
        ("grok_video_duration", "Grok duration", {str(seconds): f"{seconds} seconds" for seconds in range(1, 16)}),
        ("gemini_video_duration", "Veo duration", {str(seconds): f"{seconds} seconds" for seconds in (4, 6, 8)}),
        ("video_resolution", "Grok resolution", RESOLUTIONS),
    )),
)


def defaults_view(user, saved):
    """Show the user's saved defaults; each setting can return to the service default."""
    blocks = [_note("Options you choose in a command or the generation form still win. "
                    "Defaults are skipped where a provider or operation does not support them.")]
    for heading, note, settings in DEFAULT_SECTIONS:
        blocks.append({"type": "header", "text": _plain(heading)})
        for key, label, choices in settings:
            options = {SERVICE_DEFAULT: f"Service default ({choices[user_defaults.service_default(key)]})", **choices}
            blocks.append(_input("defaults", key, label, _select(key, options, saved.get(key, SERVICE_DEFAULT))))
        if note:
            blocks.append(_note(note))
    return {
        "type": "modal", "callback_id": DEFAULTS_CALLBACK_ID, "title": _plain("Your slop-bot defaults"),
        "submit": _plain("Save"), "close": _plain("Cancel"),
        "private_metadata": json.dumps({"user": user}), "blocks": blocks,
    }


def defaults_submission(view):
    """Validate the defaults form; return (errors, user, settings to save)."""
    values = _values(view)
    errors, saved = {}, {}
    for _heading, _note_text, settings in DEFAULT_SECTIONS:
        for key, _label, choices in settings:
            selected = ((values.get(key) or {}).get("selected_option") or {}).get("value") or SERVICE_DEFAULT
            if selected in choices:
                saved[key] = selected
            elif selected != SERVICE_DEFAULT:
                errors[f"defaults_{key}_block"] = "Choose one of the listed options."
    return errors, json.loads(view["private_metadata"])["user"], saved


def defaults_saved_view(saved):
    """Confirm a save by listing every setting as it now resolves."""
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": (
        "*Saved.* New commands and generation forms use these defaults. "
        "Run `/slop-bot --defaults` to change them.")}}]
    for heading, _note_text, settings in DEFAULT_SECTIONS:
        lines = [f"*{heading}*"]
        for key, label, choices in settings:
            value = saved.get(key)
            lines.append(f"{label}: {choices[value]}" if value else
                         f"{label}: {choices[user_defaults.service_default(key)]} _(service default)_")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}})
    return {
        "type": "modal", "callback_id": DEFAULTS_CALLBACK_ID, "title": _plain("Your slop-bot defaults"),
        "close": _plain("Done"), "blocks": blocks,
    }
