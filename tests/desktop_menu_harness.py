"""GUI harness for tests/test_desktop_gui.py: File > New Window / New Independent Workspace.

Runs the real fiberbrowser.desktop.DesktopApp (from the tree on PYTHONPATH) with
a stub HTTP server instead of the FiberBrowser server, then fires the real
native NSMenu items on the main thread (as a click or Cmd+N does) and counts
the native windows pywebview actually created after WAIT seconds.

usage: python tests/desktop_menu_harness.py <port> <out.json> [wait_s]
"""
import http.server
import json
import os
import sys
import threading
import time

PORT = int(sys.argv[1])
OUT = sys.argv[2]
WAIT = float(sys.argv[3]) if len(sys.argv) > 3 else 60.0


class Stub(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"{}" if self.path.startswith("/api/") else b"<html><body>stub</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "application/json" if self.path.startswith("/api/") else "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    import webview
    from PyObjCTools import AppHelper
    import AppKit
    from fiberbrowser import desktop

    app = desktop.DesktopApp(port=PORT)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Stub)

    def start_server():
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    app.start_server = start_server
    app.stop_server = lambda timeout=8.0: None
    result = {"steps": []}

    def native_count():
        from webview.platforms.cocoa import BrowserView
        return len(BrowserView.instances)

    def fire(menu_title, item_title):
        done = threading.Event()
        info = {}

        def on_main():
            info["thread"] = threading.current_thread().name
            main = AppKit.NSApp.mainMenu()
            menu = main.itemWithTitle_(menu_title).submenu()
            idx = menu.indexOfItemWithTitle_(item_title)
            info["index"] = int(idx)
            if idx >= 0:
                menu.performActionForItemAtIndex_(idx)
            done.set()

        AppHelper.callAfter(on_main)
        done.wait(10)
        return info

    def driver():
        # wait for _boot to load the first window and install the menu
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (app._ready and getattr(app, "_main_menu", None) is not None):
            time.sleep(0.2)
        time.sleep(2)
        result["before"] = {"native": native_count(), "app_windows": len(app.windows),
                            "pywebview_windows": len(webview.windows)}
        for menu_title, item in (("File", "New Window"), ("File", "New Independent Workspace")):
            base = native_count()
            t0 = time.monotonic()
            info = fire(menu_title, item)
            appeared = None
            while time.monotonic() - t0 < WAIT:
                if native_count() > base:
                    appeared = round(time.monotonic() - t0, 2)
                    break
                time.sleep(0.5)
            result["steps"].append({"item": item, "fired_on": info.get("thread"), "menu_index": info.get("index"),
                                    "native_after": native_count(), "app_windows_after": len(app.windows),
                                    "pywebview_windows_after": len(webview.windows),
                                    "seconds_until_window": appeared, "waited_s": WAIT})
        # In-page path (Workspace button): window.open -> pywebview.api.open_window (worker thread)
        t0 = time.monotonic()
        before = native_count()
        app._api.open_window(app.base + "/?workspace=new")  # what js_bridge_call does, on this (non-main) thread
        appeared = None
        while time.monotonic() - t0 < 20:
            if native_count() > before:
                appeared = round(time.monotonic() - t0, 2)
                break
            time.sleep(0.5)
        result["js_api_open_window"] = {"native_after": native_count(), "seconds_until_window": appeared}
        with open(OUT, "w") as fh:
            json.dump(result, fh, indent=1)
        os._exit(0)

    threading.Thread(target=driver, daemon=True).start()
    app.run()


if __name__ == "__main__":
    main()
