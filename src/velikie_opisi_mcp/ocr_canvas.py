"""One bounded detail pass. Each JPEG is a single rectangle from one source."""
import base64
import io
import math

from PIL import Image, ImageEnhance


def instruction(scans, targets):
    sizes = []
    for scan in scans:
        with Image.open(io.BytesIO(base64.b64decode(scan["image_base64"], validate=True))) as page:
            sizes.append(f"{scan['image_id']} ({page.width}×{page.height})")
    return """
Если всё видно, сразу верни JSON-массив. Иначе один раз запроси увеличения только трудных мест.
Не собирай коллажи, не уменьшай листы. Один фрагмент — один прямоугольник одного листа.
Вместо ответа верни только объект {"crops":[[fdiid,x,y,ширина,высота,масштаб,поворот,контраст],...]}.
Координаты в пикселях от левого верхнего угла оригинала. Последние три числа необязательны:
масштаб 1–4 (по умолчанию 2), поворот по часовой стрелке 0/90/180/270 (0), контраст 0.5–3 (1).
До 8 фрагментов за один приём, до 4096 px по стороне и 24 Мп суммарно после увеличения.
Размеры по fdiid: """ + ", ".join(sizes) + ". Затем дай итоговый JSON-массив по основным листам " + str(targets) + "."


def plan(sources, crops):
    """Share the pixel budget between requested regions without downsampling."""
    if not isinstance(crops, list) or len(crops) > 8:
        return []
    regions = []
    pixels = extra = 0
    for spec in crops:
        if not isinstance(spec, list) or not 5 <= len(spec) <= 8:
            continue
        if not all(type(v) is int for v in spec[:5]) or not all(type(v) in (int, float) for v in spec[5:]):
            continue
        sheet, x, y, w, h, zoom, rotation, contrast = spec + [2, 0, 1][len(spec) - 5:]
        if (sheet not in sources or x < 0 or y < 0 or not 0 < w <= 4096 or not 0 < h <= 4096
                or not 1 <= zoom <= 4 or rotation not in (0, 90, 180, 270) or not 0.5 <= contrast <= 3):
            continue
        if pixels + w * h > 24_000_000:
            continue
        with Image.open(io.BytesIO(base64.b64decode(sources[sheet], validate=True))) as page:
            if x + w > page.width or y + h > page.height:
                continue
        zoom = min(zoom, 4096 / max(w, h))
        pixels += w * h
        extra += w * h * (zoom ** 2 - 1)
        regions.append((sheet, (x, y, w, h), zoom, rotation, contrast))
    fraction = min(1, (24_000_000 - pixels) / extra) if extra else 1
    for sheet, rect, zoom, rotation, contrast in regions:
        yield sheet, rect, math.sqrt(1 + fraction * (zoom ** 2 - 1)), rotation, contrast


def render(scans, crops):
    sources = {s["image_id"]: s["image_base64"] for s in scans}
    reply = []
    size = 0
    for sheet, rect, zoom, rotation, contrast in plan(sources, crops):
        x, y, w, h = rect
        with Image.open(io.BytesIO(base64.b64decode(sources[sheet], validate=True))) as page:
            part = page.crop((x, y, x + w, y + h)).convert("RGB")
        if zoom != 1:
            part = part.resize((int(w * zoom), int(h * zoom)), Image.Resampling.LANCZOS)
        if rotation:
            part = part.rotate(-rotation, expand=True)
        if contrast != 1:
            part = ImageEnhance.Contrast(part).enhance(contrast)
        with io.BytesIO() as output:
            part.save(output, format="JPEG", quality=95)
            if size + output.tell() > 16_000_000:
                continue
            size += output.tell()
            reply.append((sheet, rect, base64.b64encode(output.getvalue()).decode("ascii")))
    return reply
