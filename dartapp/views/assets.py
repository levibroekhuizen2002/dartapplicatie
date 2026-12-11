"""Paths and local fallback loading for browser assets."""

import os
import urllib.request

PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(PACKAGE_DIR, "static")
VUE_PATH = os.path.join(STATIC_DIR, "vendor", "vue.js")
TAILWIND_PATH = os.path.join(STATIC_DIR, "vendor", "tailwind.css")
LOGO_PATH = os.path.join(STATIC_DIR, "images", "logo.jpg")

def ensure_local_scripts():
    os.makedirs(os.path.dirname(VUE_PATH), exist_ok=True)
    try:
        if not os.path.exists(VUE_PATH) or os.path.getsize(VUE_PATH) < 10000:
            print("Downloaden lokale Vue.js voor 100% iPhone compatibiliteit")
            req = urllib.request.Request("https://cdn.jsdelivr.net/npm/vue@3/dist/vue.global.prod.js", headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=10) as resp, open(VUE_PATH, 'wb') as f:
                f.write(resp.read())
        if not os.path.exists(TAILWIND_PATH) or os.path.getsize(TAILWIND_PATH) < 10000:
            print("Downloaden lokale Tailwind CSS voor 100% iPhone compatibiliteit...")
            req = urllib.request.Request("https://cdn.jsdelivr.net/npm/tailwindcss@2.2.19/dist/tailwind.min.css", headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=10) as resp, open(TAILWIND_PATH, 'wb') as f:
                f.write(resp.read())
    except Exception as e:
        print(f"Let op: Kon lokale scripts niet downloaden ({e}), online CDN wordt gebruikt.")

