# ruff: noqa: F811 -- pytest fixtures
"""Our own server for the replay of the setup chat (northstar-spine, scripts/check_setup_chat.py), and no test of its own.

The real routes, the real reading and saving on a database in memory. Only the model is made up: it answers what the
replay gives it, after as many seconds as the replay says. Start it with
  LIVE_SETUP_PORT=8123 python -m pytest -q -s tests/live_setup_chat.py
POST /live/next sets the next answer, GET /live/state shows what is saved, POST /live/stop ends it."""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sqlmodel import select

from app.models import SetupFill
from app.services.setup_fill import worker
from tests.settings_fixtures import CLIENT_ORG, OLIVE, http, signed_in  # noqa: F401
from tests.test_setup_fill_autofill import member  # noqa: F401
from tests.test_setup_fill_batch import reader  # noqa: F401
from tests.test_setup_fill_by_itself import settings, write
from tests.test_setup_fill_worker import enabled  # noqa: F401


def test_serve(reader, db_session):
    one, stop, plan = threading.Lock(), threading.Event(), {"seconds": 0}  # one connection to the database: one at a time

    def read_on():
        while not stop.wait(0.3):
            with one:
                db_session.expire_all()
                waits = db_session.exec(select(SetupFill.id).where(SetupFill.status == "queued")).first()
                db_session.commit()
            if waits and not stop.wait(plan["seconds"]):
                with one:
                    worker.tick(db_session.bind)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.handle_one()

        do_POST = do_GET

        def log_message(self, *_):
            pass

        def handle_one(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path == "/live/stop":
                stop.set()
            if self.path == "/live/next":
                asked = json.loads(body)
                reader.answers, plan["seconds"] = asked.get("answers", reader.answers), asked.get("seconds", 0)
                with one:
                    for group, values in asked.get("settings", {}).items():
                        write(db_session, group, **values)
            if self.path.startswith("/live/"):
                with one:
                    now = settings(db_session)
                    status, kind = 200, "application/json"
                    said = json.dumps({"rate": now.commercial.default_billing_rate, "facts": now.writer.facts}).encode()
            else:
                with one:
                    sent = {"Content-Type": self.headers["Content-Type"]} if self.headers.get("Content-Type") else {}
                    answer = reader.client.request(self.command, self.path, content=body, headers=sent)
                status, kind, said = answer.status_code, answer.headers.get("content-type", "application/json"), answer.content
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(said)))
            self.end_headers()
            self.wfile.write(said)

    server = ThreadingHTTPServer(("127.0.0.1", int(os.environ["LIVE_SETUP_PORT"])), Handler)
    threads = [threading.Thread(target=run, daemon=True) for run in (read_on, server.serve_forever)]
    for thread in threads:
        thread.start()
    until = time.monotonic() + 1800
    while not stop.wait(0.5) and time.monotonic() < until:
        pass
    server.shutdown()
    threads[0].join(10)
