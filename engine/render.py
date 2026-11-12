"""HTML template -> 1080x1350 JPEG slides via headless Chromium."""
import base64
import hashlib
import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from playwright.sync_api import sync_playwright

from .images import Photo

TEMPLATES = Path(__file__).resolve().parent / "templates"
_env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html"]))
_HL = re.compile(r"\*\*(.+?)\*\*")

DEFAULT_CTAS = [
    ("Save this for later.", "Send it to the friend who still says crypto is a scam."),
    ("Send this to your group chat.", "Follow @phisify for the stories that move money."),
    ("Save this post.", "We break down one story like this every few hours."),
    ("Share this with someone who trades.", "Then follow so you catch the next one."),
]


def _hl(text: str) -> Markup:
    """Escape, then turn **word** into a highlighted <mark>."""
    safe = str(escape(text or ""))
    return Markup(_HL.sub(r"<mark>\1</mark>", safe).replace("**", ""))


def _plain(text: str) -> str:
    return _HL.sub(r"\1", text or "").replace("**", "")


_env.filters["hl"] = _hl
_env.filters["plain"] = _plain


def _hue(seed: str) -> int:
    return int(hashlib.md5(seed.encode()).hexdigest()[:4], 16) % 360


def _number_size(text: str) -> int:
    n = len(_plain(text))
    return 250 if n <= 4 else 210 if n <= 6 else 170 if n <= 9 else 130


def _quote_size(text: str) -> int:
    n = len(_plain(text).split())
    return 64 if n <= 14 else 56 if n <= 20 else 50


def _title_size(text: str) -> int:
    n = len(text)
    return 104 if n <= 12 else 90 if n <= 18 else 76 if n <= 26 else 64


def _sub_size(text: str) -> int:
    return 40 if len(text) <= 55 else 36 if len(text) <= 75 else 32


def _body_size(text: str) -> int:
    words = len(_plain(text).split())
    return 52 if words <= 18 else 48 if words <= 25 else 42


def build_pages(
    draft: dict,
    photo: Photo | None,
    brand: dict,
    source_name: str,
    story: bool = False,
    ctas: list | None = None,
) -> list[str]:
    tpl = _env.get_template("carousel.html")
    slides = draft["slides"]
    total = len(slides) + 3  # cover + tldr + body + final
    common = {
        "brand": brand["name"], "handle": brand["handle"], "accent": brand["accent"], "total": total,
        "source_line": f"Source: {source_name}", "hue": _hue(draft.get("cover_title", "")),
        "title_size": 0, "sub_size": 0, "body_size": 46, "number_size": 200, "quote_size": 56,
    }
    photo_uri = "data:image/jpeg;base64," + base64.b64encode(photo.data).decode() if photo else ""

    def page(kind: str, index: int, **kw) -> str:
        return tpl.render(**{**common, "kind": kind, "index": index, **kw})

    pages = [page(
        "cover", 1,
        title=draft["cover_title"], subtitle=draft["cover_subtitle"], kicker=draft.get("kicker", ""),
        title_size=_title_size(draft["cover_title"]), sub_size=_sub_size(draft["cover_subtitle"]),
        photo_uri=photo_uri, credit=photo.credit if photo else "", story=story,
    )]
    if story:
        return pages

    pages.append(page("tldr", 2, items=draft.get("tldr", [])))
    for i, s in enumerate(slides, start=3):
        extra = {}
        if s["type"] == "stat":
            extra["number_size"] = _number_size(s["number"])
        elif s["type"] == "quote":
            extra["quote_size"] = _quote_size(s["quote"])
        elif s["type"] == "text":
            extra["body_size"] = _body_size(s["body"])
        pages.append(page(s["type"], i, s=s, **extra))

    ctas = ctas or DEFAULT_CTAS
    cta_main, cta_sub = ctas[_hue(draft.get("cover_subtitle", "")) % len(ctas)]
    pages.append(page(
        "final", total, body=draft["why_it_matters"], theme=draft.get("theme", ""),
        body_size=_body_size(draft["why_it_matters"]), cta_main=cta_main, cta_sub=cta_sub,
    ))
    return pages


def make_story(cover: Path, out_path: Path) -> Path:
    """1080x1920 Story: the 4:5 cover centred on a blurred, darkened copy of itself."""
    from PIL import Image, ImageEnhance, ImageFilter

    img = Image.open(cover).convert("RGB")
    bg = img.resize((1080, 1350)).resize((1536, 1920)).crop((228, 0, 1308, 1920))
    bg = ImageEnhance.Brightness(bg.filter(ImageFilter.GaussianBlur(40))).enhance(0.55)
    bg.paste(img.resize((1080, 1350)), (0, (1920 - 1350) // 2))
    bg.save(out_path, "JPEG", quality=92)
    return out_path


def render(pages: list[str], out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1080, "height": 1350}, device_scale_factor=1)
        for i, html in enumerate(pages, start=1):
            page.set_content(html, wait_until="networkidle", timeout=30000)
            page.evaluate("document.fonts.ready")
            path = out_dir / f"{i:02d}.jpg"
            page.screenshot(path=str(path), type="jpeg", quality=92, full_page=False)
            paths.append(path)
        browser.close()
    return paths
