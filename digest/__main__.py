import argparse
import os
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

from .ai import AIError, connect
from .chatgpt import CALLBACK, ChatGPT
from .store import Store


def login(store, launch=None):
    ai = ChatGPT(store)
    result = []

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The request URL contains a single-use authorization code.

        def do_GET(self):
            if urlsplit(self.path).path != "/auth/callback":
                self.send_error(404)
                return
            try:
                ai.finish(CALLBACK + "?" + urlsplit(self.path).query)
            except AIError as error:
                result.append(error)
            else:
                result.append(None)
            self.send_response(400 if result[0] else 200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b"Sign-in failed. Return to the terminal." if result[0]
                             else b"Daily Digest connected. You can close this tab.")

    with HTTPServer((os.getenv("DIGEST_CALLBACK_HOST", "127.0.0.1"), 1455), Callback) as server:
        server.timeout = 1
        url = ai.login_url()
        print("Continue with ChatGPT in your browser.", flush=True)
        if launch is not None:
            launch(url)
        elif not webbrowser.open(url):
            print(url, flush=True)
        deadline = time.monotonic() + 600
        while not result and time.monotonic() < deadline:
            server.handle_request()
        if not result:
            raise AIError("timeout")
        if result[0]:
            raise result[0]
        print("Connected to ChatGPT.")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default=os.getenv("DIGEST_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=8000)
    commands.add_parser("login")
    commands.add_parser("ask").add_argument("prompt")
    commands.add_parser("sources").add_argument("topic")
    commands.add_parser("preview").add_argument("slot", choices=("morning", "night"))
    args = parser.parse_args()
    store = Store()
    try:
        if args.command == "serve":
            import uvicorn
            from .web import create_app
            uvicorn.run(create_app(store), host=args.host, port=args.port, access_log=False)
        elif args.command == "preview":
            from .render import preview
            preview(store, connect(store), args.slot, store.db_path.parent)
        elif args.command == "sources":
            from .sources import report
            report(connect(store), args.topic)
        elif args.command == "login":
            login(store)
        else:
            print(connect(store).complete("Follow the user's instruction exactly.", args.prompt))
    except AIError as error:
        retry = f" Retry after {error.retry_at}." if error.retry_at else ""
        parser.exit(1, f"AI error: {error.kind}.{retry}\n")


if __name__ == "__main__":
    main()
