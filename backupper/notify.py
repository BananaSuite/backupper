"""Telling someone when backups stop working, and when they work again.

A problem is reported once when it starts and once when it ends, not on every
run. Three ways out, any of which may be configured under ``[notify]``:

``command``
    a program run with the subject as its last argument and the text on its
    input;
``webhook``
    an http(s) address that gets ``{"text": ...}`` as JSON;
``[notify.email]``
    a message through an SMTP server.
"""

from __future__ import annotations

import json
import logging
import smtplib
import socket
import subprocess
import time
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .util import read_json, write_json

log = logging.getLogger("backupper")


class Notifier:
    def __init__(self, settings: dict[str, Any], state: Path, origin: str = "") -> None:
        self.settings = settings or {}
        self.state = state
        self.origin = origin or socket.gethostname()
        self.open: dict[str, float] = read_json(state, {}) or {}

    def problem(self, key: str, text: str) -> None:
        log.error("%s", text)
        if key not in self.open:
            self.open[key] = time.time()
            write_json(self.state, self.open)
            self.send(f"backupper on {self.origin}: problem", text)

    def fine(self, key: str, text: str) -> None:
        if key in self.open:
            del self.open[key]
            write_json(self.state, self.open)
            self.send(f"backupper on {self.origin}: back to normal", text)

    def settle(self, prefix: str, still: set[str], text: str) -> None:
        """Close the problems under *prefix* that are not in *still*."""
        for key in [key for key in self.open if key.startswith(prefix) and key not in still]:
            self.fine(key, text)

    def send(self, subject: str, text: str) -> None:
        for name, way in (("command", self._command), ("webhook", self._webhook), ("email", self._email)):
            if self.settings.get(name):
                try:
                    way(subject, text)
                except Exception as error:  # a broken notifier must not stop a backup
                    log.error("could not notify through %s: %s", name, error)

    def _command(self, subject: str, text: str) -> None:
        argv = [str(part) for part in self.settings["command"]] + [subject]
        subprocess.run(argv, input=text.encode(), check=True, timeout=60)

    def _webhook(self, subject: str, text: str) -> None:
        address = str(self.settings["webhook"])
        if not address.startswith(("https://", "http://")):
            raise ValueError("the webhook is not an http(s) address")
        body = json.dumps({"text": f"{subject}\n{text}"}).encode()
        request = urllib.request.Request(address, data=body,  # noqa: S310 - scheme checked above
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20):  # noqa: S310
            pass

    def _email(self, subject: str, text: str) -> None:
        mail = self.settings["email"]
        message = EmailMessage()
        message["Subject"], message["From"], message["To"] = subject, mail["from"], mail["to"]
        message.set_content(text)
        secure = mail.get("tls", "starttls")
        server = (smtplib.SMTP_SSL if secure == "ssl" else smtplib.SMTP)(mail["host"], mail.get("port", 587), timeout=30)
        with server:
            if secure == "starttls":
                server.starttls()
            if mail.get("username"):
                server.login(mail["username"], Path(mail["password_file"]).read_text().strip())
            server.send_message(message)
