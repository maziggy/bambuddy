"""Check the Pillow wheel against ordinary PrintOps image operations."""

from io import BytesIO

from PIL import Image, ImageMath, __version__

assert __version__ == "13.0.0+printops.1"
for codec in ("PNG", "JPEG", "WEBP"):
    stream = BytesIO()
    Image.new("RGB", (4, 3), "white").save(stream, format=codec)
    stream.seek(0)
    with Image.open(stream) as image:
        image.load()
        assert image.size == (4, 3)
        assert image.format == codec

values = Image.new("I", (1, 1), 8)
result = ImageMath.lambda_eval(lambda args: args["image"] / 2, image=values)
assert result.getpixel((0, 0)) == 4
