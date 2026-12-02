from io import BytesIO

from PIL import Image, ImageDraw, ImageFont


def font(size, bold=False):
    for name in (("arialbd.ttf", "DejaVuSans-Bold.ttf") if bold else ("arial.ttf", "DejaVuSans.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def render(name, text, theme):
    dark = theme == "dark"
    bg, fg, muted = ("#131821", "#f0f3f6", "#a9b5c3") if dark else ("#ffffff", "#17202a", "#546472")
    body = font(27)
    lines = []
    for paragraph in text.split("\n"):
        line = ""
        for word in paragraph.split():
            merged = f"{line} {word}".strip()
            if line and body.getlength(merged) > 690:
                lines.append(line)
                line = ""
            for char in word:
                if body.getlength(line + char) > 690:
                    lines.append(line)
                    line = ""
                line += char
            line += " "
        lines.append(line.rstrip())
    # Long drafts remain available in full in the editable Telegram message.
    if len(lines) > 28:
        lines = lines[:27] + ["…"]
    image = Image.new("RGB", (768, 150 + 38 * len(lines)), bg)
    draw = ImageDraw.Draw(image)
    draw.ellipse((36, 27, 96, 87), fill="#346b94")
    draw.text((66, 57), name[:1].upper(), font=font(29, True), fill="white", anchor="mm")
    draw.text((112, 28), name, font=font(25, True), fill=fg)
    draw.text((112, 62), "@" + name.lstrip("@"), font=font(19), fill=muted)
    for index, line in enumerate(lines):
        draw.text((37, 108 + index * 38), line, font=body, fill=fg)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


