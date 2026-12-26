"""Render a synthetic queue with a real, offline, idle worker in a disposable profile."""

import json
import os
import sys
import tempfile
import time
from pathlib import Path


def run():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from local_origin import OFFLINE_ARIA2_ARGS
    from PyQt6.QtCore import QTimer

    import main_ui
    from app_state import save_preferences
    from download_controller import DownloadStats
    from engine_manager import Aria2Engine
    from hydownload.backend import Backend

    main_ui.send_notification = lambda *args, **kwargs: None
    save_preferences({"clipboard": False, "sleep": False})
    app = main_ui.HyDownloadApplication(["benchmark"])
    app.setStyleSheet(main_ui.get_resource_path("styles.qss").read_text(encoding="utf8"))
    _, mono = main_ui.configure_fonts(app)

    def factory(**kwargs):
        return Aria2Engine(**kwargs, extra_args=list(OFFLINE_ARIA2_ARGS))

    window = main_ui.MainWindow(mono, backend_factory=lambda *a: Backend(*a, port=0, engine_factory=factory))
    window.show()
    start = time.monotonic()
    out = {}

    def measure():
        if not window._engine_port:
            if time.monotonic() - start > 10:
                window.close()
            else:
                QTimer.singleShot(100, measure)
            return
        out["ready_s"] = round(time.monotonic() - start, 3)
        wall = time.monotonic()
        cpu = time.process_time()

        def sample():
            out["idle_app_cpu_percent"] = round(
                100 * (time.process_time() - cpu) / (time.monotonic() - wall), 3
            )
            rows = [
                DownloadStats(
                    f"{i:016x}", f"File {i}.bin", "active", 10**6, 500000, 1048576, 0, 50, 1, 1, 0, 0
                )
                for i in range(1000)
            ]
            for n in [100, 500, 1000]:
                t = time.monotonic()
                window._on_stats_updated(rows[:n], {}, [])
                window.grab()
                assert window.tree.topLevelItemCount() == n
                out[f"initial_{n}_ms"] = round(1000 * (time.monotonic() - t), 1)
                t = time.monotonic()
                window._on_stats_updated(rows[:n], {}, [])
                window.grab()
                out[f"refresh_{n}_ms"] = round(1000 * (time.monotonic() - t), 1)
            window.close()

        QTimer.singleShot(10000, sample)

    QTimer.singleShot(100, measure)
    app.exec()
    if not out:
        raise RuntimeError("Worker did not connect")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA"):
            os.environ[key] = temp
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        run()
