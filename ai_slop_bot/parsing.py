"""Flag parsing and directive syntax for /slop-bot commands."""

import re
import urllib.parse
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation

import media_refs
import model_config
import user_defaults


# Preset voices are words ("eve"); custom-voice ids are 8-char lowercase
# alphanumeric and may start with a digit.
_VOICE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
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
EMOJI_DIRECTIVE = " [Respond only with emojis. No text.]"
_RESOLUTION_HELP = (
    "Use -r with 480, 720, or 1080 (a trailing \"p\" is fine), for example "
    "/slop-bot -v -r 720 a corgi surfing."
)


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


@dataclass
class ParsedCommand:
    """Result of parsing a /slop-bot command string."""
    mode: str  # "text", "image", or "video"
    display_text: str = ""
    prompt_text: str = ""
    emoji_mode: bool = False
    potato_mode: bool = False
    bufo_mode: bool = False
    backend_override: str | None = None
    search_mode: str = "auto"
    search_error: str | None = None
    usage: bool = False
    report: bool = False
    gallery: bool = False
    gif: bool = False  # Image mode, animated
    gif_duration: int | None = None
    video_duration: int | None = None
    video_resolution: str | None = None
    resolution_error: str | None = None
    video_op: str | None = None
    video_source_url: str | None = None
    pay_amount: Decimal | None = None
    pay_test_amount: Decimal | None = None
    pay_error: str | None = None
    credit_target: str | None = None
    credit_amount: float | None = None
    upload_requested: bool = False
    source_image: media_refs.ReferenceImage | None = None
    reference_images: list[media_refs.ReferenceImage] = field(default_factory=list)
    voices: list[str] = field(default_factory=list)


def parse_command(input_str: str) -> ParsedCommand:
    """Parse flags (-i, -e, -b <name>) and [hidden directive] syntax from input.

    Flags can appear in any order. Remaining tokens form the prompt.
    """
    tokens = input_str.split()
    image_mode = False
    gif_mode = False
    gif_duration = None
    video_mode = False
    video_duration = None
    video_resolution = None
    resolution_error = None
    emoji_mode = False
    potato_mode = False
    bufo_mode = False
    usage_mode = False
    report_mode = False
    gallery_mode = False
    backend_override = None
    search_modes = set()
    pay_amount = None
    pay_test_amount = None
    pay_flags = set()
    pay_error = None
    video_op = None
    video_source_url = None
    credit_target = None
    credit_amount = None
    upload_requested = False
    source_image = None
    reference_images = []
    voices = []

    # Extract flags
    prompt_tokens = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        lower = _normalize_flag_token(token)
        if lower == "-i":
            image_mode = True
        elif lower in ("-gif", "--gif"):
            image_mode = gif_mode = True
            if i + 1 < len(tokens) and tokens[i + 1].isdecimal():
                i += 1
                gif_duration = int(tokens[i])
        elif lower == "-v":
            video_mode = True
            if i + 1 < len(tokens) and tokens[i + 1].isdigit():
                i += 1
                video_duration = int(tokens[i])
        elif lower == "-e":
            emoji_mode = True
        elif lower == "-p":
            potato_mode = True
        elif lower in ("-s", "--search"):
            search_modes.add("required")
        elif lower in ("-t", "--no-search"):
            search_modes.add("off")
        elif lower in ("-bufo", "--bufo"):
            bufo_mode = True
        elif lower in ("-u", "--usage"):
            usage_mode = True
        elif lower in ("-report", "--report"):
            report_mode = True
        elif lower in ("-g", "--gallery"):
            gallery_mode = True
        elif lower == "-b":
            if i + 1 < len(tokens):
                i += 1
                backend_override = tokens[i].lower()
        elif lower in ("-r", "--resolution"):
            resolution = None
            if i + 1 < len(tokens):
                i += 1
                resolution = model_config.normalize_resolution(tokens[i])
            if resolution:
                video_resolution = resolution
            else:
                # Silently dropping a typo'd resolution would bill the user for
                # a video at the wrong size, so surface it instead.
                resolution_error = _RESOLUTION_HELP
        elif lower in ("-pay", "--pay", "-pay-test", "--pay-test"):
            flag = "-pay-test" if lower.endswith("-test") else "-pay"
            pay_flags.add(flag)
            pay_error = f"Use /slop-bot {flag} <amount>, for example /slop-bot {flag} 10."
            if i + 1 < len(tokens):
                i += 1
                try:
                    amount = Decimal(tokens[i])
                    if flag == "-pay-test":
                        pay_test_amount = amount
                    else:
                        pay_amount = amount
                    pay_error = None
                except InvalidOperation:
                    prompt_tokens.append(token)
                    prompt_tokens.append(tokens[i])
        elif lower == "--upload":
            upload_requested = True
        elif lower in ("--edit-video", "--extend-video"):
            if i + 1 < len(tokens):
                i += 1
                url = media_refs.parse_reference_url(tokens[i])
                parsed_url = urllib.parse.urlparse(url)
                if parsed_url.scheme in ("http", "https") and parsed_url.netloc:
                    video_mode = True
                    video_op = "edit" if lower == "--edit-video" else "extend"
                    video_source_url = url
                else:
                    prompt_tokens.append(token)
                    prompt_tokens.append(tokens[i])
            else:
                prompt_tokens.append(token)
        elif lower in ("--edit", "--ref", "--start"):
            if i + 1 < len(tokens):
                i += 1
                role = {
                    "--edit": "edit",
                    "--ref": "reference",
                    "--start": "start",
                }[lower]
                try:
                    reference = media_refs.reference_from_url(tokens[i], role=role)
                except ValueError:
                    prompt_tokens.append(token)
                    prompt_tokens.append(tokens[i])
                else:
                    if role == "start":
                        source_image = reference
                    else:
                        reference_images.append(reference)
            else:
                prompt_tokens.append(token)
        elif lower == "--voice":
            if i + 1 < len(tokens):
                i += 1
                voice = tokens[i].lower().strip(",")
                if _VOICE_ID.match(voice):
                    voices.append(voice)
                else:
                    prompt_tokens.append(token)
                    prompt_tokens.append(tokens[i])
            else:
                prompt_tokens.append(token)
        elif lower in ("-credit", "--credit"):
            if i + 2 < len(tokens):
                i += 1
                credit_target = tokens[i]
                i += 1
                try:
                    credit_amount = float(tokens[i])
                except ValueError:
                    prompt_tokens.append(token)
                    prompt_tokens.append(credit_target)
                    prompt_tokens.append(tokens[i])
                    credit_target = None
        else:
            prompt_tokens.append(token)
        i += 1

    text = " ".join(prompt_tokens)

    if emoji_mode:
        text += EMOJI_DIRECTIVE

    display_text, prompt_text = split_brackets(text)

    mode = "video" if video_mode else "image" if image_mode else "text"
    if len(pay_flags) > 1:
        pay_error = "Use -pay for real credits or -pay-test for sandbox testing in separate commands."
    search_mode = next(iter(search_modes)) if len(search_modes) == 1 else "auto"
    search_error = None
    if len(search_modes) > 1:
        search_error = "Use -s to require web search or -t for no web search, not both."
    elif search_modes and mode != "text":
        search_error = "-s and -t apply to text replies; remove them when using -i, --gif, or -v."
    elif search_mode == "required" and (emoji_mode or bufo_mode):
        search_error = "-s needs a text reply with source links; remove -e or -bufo."
    elif emoji_mode or bufo_mode:
        search_mode = "off"
    return ParsedCommand(
        mode=mode,
        display_text=display_text,
        prompt_text=prompt_text,
        emoji_mode=emoji_mode,
        potato_mode=potato_mode,
        bufo_mode=bufo_mode,
        backend_override=backend_override,
        search_mode=search_mode,
        search_error=search_error,
        usage=usage_mode,
        report=report_mode,
        gallery=gallery_mode,
        gif=gif_mode,
        gif_duration=gif_duration,
        video_duration=video_duration,
        video_resolution=video_resolution,
        resolution_error=resolution_error,
        video_op=video_op,
        video_source_url=video_source_url,
        pay_amount=pay_amount,
        pay_test_amount=pay_test_amount,
        pay_error=pay_error,
        credit_target=credit_target,
        credit_amount=credit_amount,
        upload_requested=upload_requested,
        source_image=source_image,
        reference_images=reference_images,
        voices=voices,
    )


def parse_generation_form(request: dict) -> ParsedCommand:
    """Turn validated form options into a command without scanning prompt flags.

    In particular, a prompt containing '-pay', '--credit', or '-v' remains text.
    Modal jobs still take the same validation, balance, and provider paths.
    """
    prompt = request["prompt"]
    output = request.get("output", "normal")
    if output == "emoji":
        prompt += EMOJI_DIRECTIVE
    display_text, prompt_text = split_brackets(prompt)
    return ParsedCommand(
        mode=request["mode"], display_text=display_text, prompt_text=prompt_text,
        backend_override=request["backend"], potato_mode=request.get("potato", False),
        emoji_mode=output == "emoji", bufo_mode=output == "bufo",
        search_mode=request.get("search", "off"),
        gif=request.get("gif", False), gif_duration=request.get("gif_duration"),
        video_duration=request.get("duration"), video_resolution=request.get("resolution"),
        video_op=request.get("video_op"), video_source_url=request.get("video_url"),
        voices=request.get("voices", []),
    )


def apply_defaults(parsed: ParsedCommand, saved: dict, *, has_references: bool = False) -> ParsedCommand:
    """Fill generation options a command left unset from the user's saved defaults.

    Explicit options win, then saved defaults, then service defaults. A default
    is skipped where the chosen provider or operation cannot use it, so defaults
    never turn a valid command into an error. Form submissions skip this step:
    the form shows saved defaults, so everything it sends was chosen explicitly.
    """
    backend = parsed.backend_override or saved.get(f"{parsed.mode}_backend")
    changes = {"backend_override": backend}
    backend = backend or user_defaults.service_default(f"{parsed.mode}_backend")
    # -s and -t are the only search flags, so "auto" means the command chose
    # neither. Emoji and Bufo replies already have search off.
    if parsed.mode == "text" and parsed.search_mode == "auto":
        # Gemini cannot search in Slack; like the form, an unchosen mode turns off.
        changes["search_mode"] = "off" if backend == "gemini" else saved.get("text_search", "auto")
    if parsed.gif and parsed.gif_duration is None:
        changes["gif_duration"] = int(user_defaults.resolve("gif_duration", saved))
    if parsed.mode == "video" and backend in ("grok", "gemini"):
        duration = saved.get(f"{backend}_video_duration")
        if not parsed.video_duration and duration:
            # Grok's reference-to-video limit; the form also caps loose references here.
            limit = 10 if backend == "grok" and has_references else 15
            changes["video_duration"] = min(int(duration), limit)
        # Grok edits and extensions follow the source clip's resolution.
        if not parsed.video_resolution and backend == "grok" and not parsed.video_op:
            changes["video_resolution"] = saved.get("video_resolution")
    return replace(parsed, **changes)


def split_brackets(text: str) -> tuple[str, str]:
    """Split prompt text into (display_text, prompt_text) using the bracket syntax.

    Also used for Continue-button follow-ups, which skip flag parsing but keep
    the hidden/shown directives.
    """
    # Parse [hidden] (sent to LLM, stripped from channel display) and
    # ]shown[ (shown in channel, stripped from LLM input) via a single
    # left-to-right walk so the closing ] of a [hidden] pair isn't
    # mistaken for the opening of a ]shown[ pair.
    segments: list[tuple[str, str]] = []
    state = "neutral"
    buf = ""
    for ch in text:
        if state == "neutral":
            if ch == "[":
                if buf:
                    segments.append(("normal", buf))
                    buf = ""
                state = "hidden"
            elif ch == "]":
                if buf:
                    segments.append(("normal", buf))
                    buf = ""
                state = "shown"
            else:
                buf += ch
        elif state == "hidden":
            if ch == "]":
                segments.append(("hidden", buf))
                buf = ""
                state = "neutral"
            else:
                buf += ch
        else:  # state == "shown"
            if ch == "[":
                segments.append(("shown", buf))
                buf = ""
                state = "neutral"
            else:
                buf += ch

    if state == "hidden":
        # Lone [ with no closing ]: drop from display, keep in prompt.
        segments.append(("hidden", buf))
    elif state == "shown":
        # Lone ] with no closing [: revert. The ] survives in display
        # as a literal and is stripped from prompt by the final replace.
        segments.append(("normal", "]" + buf))
    elif buf:
        segments.append(("normal", buf))

    display_text = "".join(c for t, c in segments if t in ("normal", "shown"))
    prompt_text = "".join(c for t, c in segments if t in ("normal", "hidden"))
    prompt_text = prompt_text.replace("[", "").replace("]", "")

    display_text = " ".join(display_text.split())
    prompt_text = " ".join(prompt_text.split())
    return display_text, prompt_text
