"""HyDownload launcher. The packaged self-test never opens the regular profile."""

import os
import sys


def smoke_test():
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    payload = b"HyDownload local test\n" * 20000

    class Origin(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), Origin) as origin:
        for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            os.environ[k] = temp
        for k in list(os.environ):
            if k.lower().endswith("_proxy"):
                os.environ.pop(k)
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtCore import QTimer

        import main_ui
        from app_state import STATE_DIR, save_preferences
        from engine_manager import Aria2Engine
        from hydownload.backend import Backend

        if STATE_DIR.parent != Path(temp):
            raise RuntimeError("Could not isolate test profile")
        save_preferences({"clipboard": False, "sleep": False})
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        app = main_ui.HyDownloadApplication([sys.argv[0]])
        app.setStyleSheet(main_ui.get_resource_path("styles.qss").read_text(encoding="utf8"))
        main_ui.send_notification = lambda *a, **kw: None
        _, mono = main_ui.configure_fonts(app)

        def factory(**kwargs):
            return Aria2Engine(
                **kwargs,
                allow_loopback=True, extra_args=["--enable-dht=false", "--enable-dht6=false", "--enable-peer-exchange=false"],
            )

        window = main_ui.MainWindow(
            mono, backend_factory=lambda *a: Backend(*a, port=0, engine_factory=factory)
        )
        window.show()
        result = 1

        def finish(stats, info, groups):
            nonlocal result
            if any(s.is_complete for s in stats):
                if (
                    Path(temp) / "sample.bin"
                ).read_bytes() == payload and window.tree.topLevelItemCount() == 1:
                    result = 0
                window.close()

        window.backend.updated.connect(finish)
        window.backend.submit(
            "add", f"http://127.0.0.1:{origin.server_port}/sample.bin", Path(temp), False, False, True
        )
        QTimer.singleShot(15000, window.close)
        app.exec()
        origin.shutdown()
        return result


if __name__ == "__main__":
    if os.name == "posix":
        os.umask(0o077)
    if sys.argv[1:] == ["--smoke-test"]:
        sys.exit(smoke_test())
    from main_ui import main

    sys.exit(main())
