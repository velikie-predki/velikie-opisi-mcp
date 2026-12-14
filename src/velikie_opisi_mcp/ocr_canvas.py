"""One optional image pass in an offline, sandboxed Chromium worker."""
import base64
import io
import os
import shutil

from PIL import Image
from playwright.sync_api import sync_playwright, Error


def instruction(scans, targets):
    sizes = []
    for scan in scans:
        with Image.open(io.BytesIO(base64.b64decode(scan["image_base64"], validate=True))) as page:
            sizes.append(f"{scan['image_id']} ({page.width}×{page.height})")
    return """
Если всё видно, сразу верни JSON-массив. Для трудных мест можешь один раз вместо ответа
вернуть один блок кода в тройных обратных кавычках с меткой javascript без пояснений.
Это тело async-функции Web Worker. Исходники pages — массив ImageBitmap в порядке fdiid: """ + ", ".join(sizes) + """
src = pages[0]. Сам выбери области, масштаб, поворот, фильтры и компоновку. Используй
OffscreenCanvas и emit(canvas) до 8 раз за один приём, до 4096 px по стороне и 24 Мп суммарно.
Детализируй только нужные участки. Никаких обращений к сети, файлам или другим инструментам.
После обработки дай окончательный JSON по всем основным листам """ + str(targets) + "."


# Model code never runs in Python, in the page, or in a context with Playwright bindings.
PAGE = r"""async ([sources, code]) => {
  const workerSource = 'self.onmessage = async ({data: pages}) => {\n' +
    'const src = pages[0], outputs = []; let pixels = 0;\n' +
    'function emit(c) { if (!(c instanceof OffscreenCanvas) || c.width > 4096 || c.height > 4096 || ' +
    'outputs.length >= 8 || (pixels += c.width*c.height) > 24000000) throw Error(); outputs.push(c); }\n' +
    'await (async () => {\n' + code + '\n})();\n' +
    'const images = []; for (const c of outputs) images.push(await c.convertToBlob({type:"image/jpeg",quality:0.95}));' +
    'postMessage(images); }; self.onunhandledrejection = () => postMessage([]);';
  const images = await Promise.all(sources.map(s =>
    createImageBitmap(new Blob([Uint8Array.from(atob(s), c => c.charCodeAt(0))], {type:'image/jpeg'}))));
  const url = URL.createObjectURL(new Blob([workerSource], {type:'application/javascript'}));
  const worker = new Worker(url);
  let timer;
  try {
    const blobs = await new Promise(resolve => {
      timer = setTimeout(() => resolve([]), 15000);
      worker.onerror = () => resolve([]);
      worker.onmessage = e => resolve(e.data);
      worker.postMessage(images, images);
    });
    if (!Array.isArray(blobs) || blobs.length > 8 ||
        blobs.some(b => !(b instanceof Blob) || b.type !== 'image/jpeg') ||
        blobs.reduce((n,b) => n+b.size,0) > 16000000) return [];
    return Promise.all(blobs.map(async b => {
      const bytes = new Uint8Array(await b.arrayBuffer());
      let s = '';
      for (let i=0; i<bytes.length; i+=16384) s += String.fromCharCode(...bytes.subarray(i,i+16384));
      return btoa(s);
    }));
  } finally {
    clearTimeout(timer);
    worker.terminate();
    URL.revokeObjectURL(url);
  }
}"""


def render(scans, code):
    if len(code) > 32000:
        raise ValueError("Слишком длинная программа обработки")
    with sync_playwright() as pw:
        options = {}
        if not os.path.isfile(pw.chromium.executable_path):
            if os.name == "nt":
                options["channel"] = "msedge"
            else:
                options["executable_path"] = shutil.which("google-chrome") or shutil.which("chromium")
        browser = pw.chromium.launch(headless=True, chromium_sandbox=True, **options)
        try:
            context = browser.new_context(offline=True, service_workers="block", accept_downloads=False)
            context.route("**/*", lambda route: route.abort())
            page = context.new_page()
            page.set_content("""<meta http-equiv="Content-Security-Policy"
                content="default-src 'none'; script-src 'none'; worker-src blob:; connect-src 'none'">""")
            reply = page.evaluate(PAGE, [[s["image_base64"] for s in scans], code])
        except Error:
            return []
        finally:
            browser.close()
    pixels = 0
    for data in reply:
        with Image.open(io.BytesIO(base64.b64decode(data, validate=True))) as part:
            pixels += part.width * part.height
            if part.format != "JPEG" or max(part.size) > 4096 or pixels > 24000000:
                raise ValueError("Недопустимый результат обработки")
            part.verify()
    return reply
