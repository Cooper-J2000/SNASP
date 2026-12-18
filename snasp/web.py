from __future__ import annotations

import argparse
import threading
import webbrowser

from . import __version__
from .webserver import serve


def main() -> int:
    parser = argparse.ArgumentParser(description="SNASP interactive stacking photometry web interface")
    parser.add_argument("--host", default="127.0.0.1", help="Listening address (default: 127.0.0.1)")
    parser.add_argument("--port", default=8765, type=int, help="Listening port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser automatically")
    parser.add_argument("--version", action="version", version=f"SNASP {__version__}")
    args = parser.parse_args()
    server = serve(args.host, args.port)
    url = f"http://{args.host}:{args.port}"
    print(f"SNASP Web: {url}")
    print("Press Ctrl+C to stop the server.")
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nSNASP Web stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
