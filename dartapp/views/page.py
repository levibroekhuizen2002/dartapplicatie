"""HTML page template loader."""

import hashlib
from pathlib import Path

PAGE_DIR = Path(__file__).parent
STATIC_DIR = PAGE_DIR.parent / "static"
HTML_TEMPLATE = (PAGE_DIR / "templates" / "index.html").read_text(encoding="utf-8")

for asset_path, attribute in (
    ("css/app.css", "href"),
    ("js/app.js", "src"),
):
    digest = hashlib.sha256((STATIC_DIR / asset_path).read_bytes()).hexdigest()[:12]
    original = f'{attribute}="/static/{asset_path}"'
    versioned = f'{attribute}="/static/{asset_path}?v={digest}"'
    HTML_TEMPLATE = HTML_TEMPLATE.replace(original, versioned)
