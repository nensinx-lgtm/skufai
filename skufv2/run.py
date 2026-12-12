"""Локальный запуск SKUF AI на Windows: поднимает сервер и открывает браузер."""
from __future__ import annotations

import os
import threading
import time
import webbrowser

from app import app

HOST = os.getenv("HOST", "127.0.0.1")
PORT = int(os.getenv("PORT", "5000"))


def open_browser() -> None:
    time.sleep(1.4)
    try:
        webbrowser.open(f"http://{HOST}:{PORT}/")
    except Exception:
        pass


if __name__ == "__main__":
    print()
    print("  SKUF AI  ·  локальный запуск")
    print(f"  Адрес: http://{HOST}:{PORT}/")
    print("  Остановить: Ctrl + C")
    print()
    threading.Thread(target=open_browser, daemon=True).start()
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
