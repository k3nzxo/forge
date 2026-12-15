"""Screenshots of the same pages on the live site and on the preview, desktop and mobile.
Runs in a throwaway Playwright container. Writes /out/<target>-<n>-<size>.png and /out/report.json:
status code, load time and JavaScript errors per page, so Forge can compare and check the preview."""
import json
import sys
import time

from playwright.sync_api import sync_playwright

SIZES = {"desktop": (1280, 800), "mobile": (390, 844)}
MAX_HEIGHT = 2400


def main():
    cfg = json.loads(sys.argv[1])
    report = {"pages": cfg["pages"], "results": []}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--disable-dev-shm-usage"])
        for size, (w, h) in SIZES.items():
            ctx = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=1, ignore_https_errors=False,
                                      is_mobile=size == "mobile", has_touch=size == "mobile")
            for target in ("live", "preview"):
                for n, path in enumerate(cfg["pages"]):
                    page = ctx.new_page()
                    errors = []
                    page.on("pageerror", lambda e, errors=errors: errors.append(str(e)[:300]))
                    page.on("console", lambda m, errors=errors: errors.append(m.text[:300]) if m.type == "error" else None)
                    t0 = time.monotonic()
                    status, note = None, ""
                    try:
                        resp = page.goto(cfg[target] + path, wait_until="networkidle", timeout=30000)
                        status = resp.status if resp else None
                        page.wait_for_timeout(600)               # fonts and small animations
                        height = min(MAX_HEIGHT, page.evaluate("document.documentElement.scrollHeight"))
                        page.set_viewport_size({"width": w, "height": max(h, height)})
                        page.screenshot(path=f"/out/{target}-{n}-{size}.png", animations="disabled")
                        page.set_viewport_size({"width": w, "height": h})
                    except Exception as e:
                        note = f"{type(e).__name__}: {str(e)[:200]}"
                    report["results"].append({"target": target, "page": path, "n": n, "size": size, "status": status,
                                              "ms": int((time.monotonic() - t0) * 1000), "errors": errors[:8], "note": note})
                    print(f"{target:7} {size:7} {path:24} {status} {len(errors)} errors {note}", flush=True)
                    page.close()
            ctx.close()
        browser.close()
    with open("/out/report.json", "w") as f:
        json.dump(report, f)
    print("SHOTS_OK")


if __name__ == "__main__":
    main()
