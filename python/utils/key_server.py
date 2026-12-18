"""Temporary HTTP server that hands one SSH public key to a vThunder during bootstrap.

ACOS imports SSH keys only from a URL (aXAPI `ssh-pubkey` `file-url`), so Perimeter
serves the key for the few seconds the import takes. It serves that one file from
memory and nothing else: never a directory, since the key sits next to private keys.
shortcut: plain HTTP, so a LAN attacker could swap in their own key; check the imported key's fingerprint, or use HTTPS if ACOS takes it.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


def start_pubkey_server(pubkey_path: str | Path, port: int = 8099) -> HTTPServer:
    """Serve the key at /<file name> on 0.0.0.0:port; 404 for any other path.
    Raises ValueError if the file holds a private key. Caller must shutdown()."""
    path = Path(pubkey_path)
    body = path.read_bytes()
    if b"PRIVATE KEY" in body:
        raise ValueError(f"{path} contains a private key; refusing to serve it")
    url_path = "/" + path.name

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != url_path:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass  # keep job output clean

    server = HTTPServer(("0.0.0.0", port), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
