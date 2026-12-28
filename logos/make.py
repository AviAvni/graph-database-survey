# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow==12.0.0", "pyyaml>=6.0"]
# ///
"""Makes the logos of the report from logos/sources.yaml: uv run logos/make.py [SYSTEM...]

Every logo becomes a PNG of 64 by 64 pixels, without its empty border. A logo without a background
of its own gets a white one, so that it can be seen on the dark theme. SVG files need
rsvg-convert."""

import io
import subprocess
import sys
import urllib.request
from pathlib import Path

import yaml
from PIL import Image, ImageChops, ImageDraw

HERE = Path(__file__).parent
SIZE, LARGE, MARGIN, ROUND = 64, 512, 5, 12


def download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        return reply.read(5_000_000)


def picture(data: bytes) -> Image.Image:
    if b"<svg" in data[:4000]:
        command = ["rsvg-convert", "--keep-aspect-ratio", "-w", str(LARGE), "-h", str(LARGE)]
        data = subprocess.run(command, input=data, capture_output=True, check=True).stdout
    return Image.open(io.BytesIO(data)).convert("RGBA")


def without_border(image: Image.Image) -> Image.Image:
    """Cuts off what is transparent, or white like the tile that goes behind it."""
    flat = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image).convert("RGB")
    difference = ImageChops.difference(flat, Image.new("RGB", image.size, "white")).convert("L")
    return image.crop(difference.point(lambda value: 255 * (value > 12)).getbbox())


def fitted(image: Image.Image, size: int) -> Image.Image:
    """In the middle of a transparent square of SIZE."""
    scale = size / max(image.size)
    small = image.resize([max(1, round(side * scale)) for side in image.size], Image.LANCZOS)
    square = Image.new("RGBA", (SIZE, SIZE))
    square.paste(small, ((SIZE - small.width) // 2, (SIZE - small.height) // 2))
    return square


def has_background(image: Image.Image) -> bool:
    """True if it is filled up to near its corners with something darker than white."""
    near, far = ROUND, SIZE - 1 - ROUND
    corners = [image.getpixel((x, y)) for x in (near, far) for y in (near, far)]
    return all(alpha > 200 and min(colour) < 235 for *colour, alpha in corners)


def finished(image: Image.Image) -> Image.Image:
    image = without_border(image)
    whole = fitted(image, SIZE)
    if has_background(whole) and min(image.size) > 0.9 * max(image.size):
        return whole
    mask = Image.new("L", (4 * SIZE, 4 * SIZE))
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, *mask.size), 4 * ROUND, fill=255)
    tile = Image.new("RGBA", (SIZE, SIZE), "white")
    tile.alpha_composite(fitted(image, SIZE - 2 * MARGIN))
    tile.putalpha(mask.resize((SIZE, SIZE), Image.LANCZOS))
    return tile


def main() -> None:
    sources = yaml.safe_load((HERE / "sources.yaml").read_text())
    for system in sys.argv[1:] or sources:
        finished(picture(download(sources[system]))).save(HERE / f"{system}.png", optimize=True)
        print(system)


if __name__ == "__main__":
    main()
