# SPDX-License-Identifier: GPL-3.0-or-later
"""A scripted IMAP server for tests that need the REAL imaplib client.

FakeIMAP replaces imaplib, so it cannot show how imaplib itself parses a server's bytes (literals,
response codes such as [UIDVALIDITY 7] or [COPYUID ...]) or what imaplib puts on the wire. Here the
real imaplib.IMAP4 talks over a socketpair to a thread that answers each command line with bytes the
test chose. No network is used. The answers are what the test author believes servers send (RFC
3501 / 4315 shapes); they are NOT recordings of any real server.
"""
from __future__ import annotations

import imaplib
import socket
import threading
from typing import Callable, List, Optional, Tuple

from cleanup.mail_imap import MailSession

# handler(tag, command_text) -> the full reply bytes, or None for a plain "OK done".
Handler = Callable[[str, str], Optional[bytes]]


class _Conn(imaplib.IMAP4):
    """imaplib.IMAP4 on an already-connected socket."""

    def __init__(self, sock: socket.socket) -> None:
        self._given = sock
        super().__init__("scripted")

    def open(self, host: str = "", port: int = 0, timeout: Optional[float] = None) -> None:
        self.host, self.port = host, port
        self.sock = self._given
        stream = self.sock.makefile("rb")
        if isinstance(getattr(type(self), "file", None), property):  # newer Pythons keep it in _file
            self._file = stream
        else:
            self.file = stream


def ok(tag: str, *untagged: bytes, code: str = "") -> bytes:
    """Untagged lines (without the leading "* ") followed by the tagged OK."""
    lines = b"".join(b"* " + line + b"\r\n" for line in untagged)
    return lines + tag.encode() + b" OK " + (code.encode() + b" " if code else b"") + b"done\r\n"


class ScriptedServer:
    def __init__(self, handler: Handler, signed_in: bool = True) -> None:
        self.commands: List[str] = []   # every command line the client sent, tag removed
        self._handler = handler
        client, server = socket.socketpair()
        self._server_sock = server
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        self.conn = _Conn(client)
        if signed_in:
            self.conn.state = "AUTH"

    def _serve(self) -> None:
        stream = self._server_sock.makefile("rb")
        try:
            self._server_sock.sendall(b"* OK [CAPABILITY IMAP4rev1] ready\r\n")
            while True:
                line = stream.readline()
                if not line:
                    break
                text = line.rstrip(b"\r\n").decode("utf-8", "replace")
                tag, _space, command = text.partition(" ")
                self.commands.append(command)
                reply = self._handler(tag, command)
                if reply is None:
                    # Newer imaplib asks CAPABILITY again right after LOGIN, as a real server answers it.
                    reply = ok(tag, b"CAPABILITY IMAP4rev1") if command.upper().startswith("CAPABILITY") else ok(tag)
                self._server_sock.sendall(reply)
                if command.upper().startswith("LOGOUT"):
                    break
        except OSError:
            pass

    def session(self, secrets: Tuple[str, ...] = ()) -> MailSession:
        return MailSession(self.conn, list(secrets))

    def shutdown(self) -> None:
        for sock in (self._server_sock, self.conn.sock):
            try:
                sock.close()
            except OSError:
                pass
