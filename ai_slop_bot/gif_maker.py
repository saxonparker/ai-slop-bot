"""Animated GIFs from image models: one sprite sheet, sliced into frames.

Image providers return stills, so a GIF request asks for a single grid of
animation frames. The price is one image at any length; the length only sets
how quickly the same frames play.
"""

import io

from PIL import Image


GRID = 4
FRAMES = GRID * GRID
# Trim each cell's edges, since models often draw thin lines between cells.
INSET = 0.02
MAX_EDGE = 480


def sheet_prompt(prompt: str) -> str:
    """Ask an image model for animation frames laid out in an even grid."""
    return (
        f"A sprite sheet of one short looping animation: exactly {FRAMES} frames in a {GRID}x{GRID} grid "
        f"({GRID} columns, {GRID} rows) of equal-sized cells filling the whole image edge to edge. "
        "Frames run in time order, left to right, then top to bottom. Every cell shows the same subject, "
        "art style, camera angle, scale, and background, in the same position within its cell. Only the "
        "motion changes, in small even steps, and the last frame leads smoothly back into the first. "
        "Keep the subject entirely inside each cell. No borders, gaps, grid lines, frame numbers, "
        f"or captions. The animation shows: {prompt}"
    )


def render(sheet_bytes: bytes, seconds: int) -> bytes:
    """Slice a sprite sheet into a looping GIF lasting about `seconds`."""
    with Image.open(io.BytesIO(sheet_bytes)) as image:
        sheet = image.convert("RGB")
    # Fractions of the sheet, so any size or aspect ratio divides evenly.
    cell_width, cell_height = sheet.width / GRID, sheet.height / GRID
    width, height = round(cell_width * (1 - 2 * INSET)), round(cell_height * (1 - 2 * INSET))
    if width < 1 or height < 1:
        raise ValueError("The image provider returned an image too small to animate.")
    frames = []
    for index in range(FRAMES):
        row, column = divmod(index, GRID)
        left = round((column + INSET) * cell_width)
        top = round((row + INSET) * cell_height)
        frame = sheet.crop((left, top, left + width, top + height))
        frame.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
        frames.append(frame)
    # One palette for every frame keeps still areas from flickering.
    strip = Image.new("RGB", (frames[0].width, frames[0].height * FRAMES))
    for index, frame in enumerate(frames):
        strip.paste(frame, (0, index * frame.height))
    palette = strip.quantize(colors=256)
    frames = [frame.quantize(palette=palette, dither=Image.Dither.FLOYDSTEINBERG) for frame in frames]
    output = io.BytesIO()
    # GIF delays are stored in hundredths of a second.
    delay = round(seconds * 100 / FRAMES) * 10
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], duration=delay, loop=0)
    return output.getvalue()
