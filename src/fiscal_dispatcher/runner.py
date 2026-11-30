from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx

from . import __version__
from .database import Database

LOG = logging.getLogger("fiscal_dispatcher")


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    execute_url: str
    service_token: str = field(repr=False)
    environment: str = "homologacao"
    poll_seconds: float = 2
    lease_seconds: int = 180
    timeout_seconds: int = 110
    port: int = 8080

    def __post_init__(self):
        parsed = urlsplit(self.execute_url)
        if self.environment != "homologacao":
            raise ValueError("v0.1 supports homologacao only")
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("DISPATCH_EXECUTE_URL must be HTTPS without credentials or query")
        if not self.database_url or len(self.service_token) < 32:
            raise ValueError("database and strong service token required")
        if not 1 <= self.poll_seconds <= 60 or not 30 <= self.timeout_seconds <= 180:
            raise ValueError("invalid polling or timeout")
        if self.lease_seconds < self.timeout_seconds + 30 or self.lease_seconds > 600:
            raise ValueError("lease must exceed request timeout")

    @classmethod
    def from_environment(cls):
        return cls(os.environ["DATABASE_URL"], os.environ["DISPATCH_EXECUTE_URL"],
                   os.environ["DISPATCH_SERVICE_TOKEN"],
                   os.getenv("FISCAL_ENVIRONMENT", "homologacao"),
                   float(os.getenv("DISPATCH_POLL_SECONDS", "2")),
                   int(os.getenv("DISPATCH_LEASE_SECONDS", "180")),
                   int(os.getenv("DISPATCH_TIMEOUT_SECONDS", "110")),
                   int(os.getenv("PORT", "8080")))


class Consumer:
    def __init__(self, settings, database, client):
        self.settings, self.database, self.client = settings, database, client
        self.stop = threading.Event()
        self.last_poll = 0.0
        self.last_error = False
        self.processed = 0

    def tick(self):
        job = self.database.rpc("fiscal_dispatcher_claim", self.settings.environment, self.settings.lease_seconds)
        self.last_poll = time.monotonic()
        self.last_error = False
        if not job:
            return False
        job_id, lease = job["job_id"], job["lease_token"]
        try:
            response = self.client.post(self.settings.execute_url,
                headers={"Authorization": "Bearer " + self.settings.service_token,
                         "User-Agent": "InovaFiscal-Dispatcher/" + __version__},
                json={"jobId": job_id, "leaseToken": lease},
                timeout=self.settings.timeout_seconds, follow_redirects=False)
            if response.status_code not in (200, 202, 409):
                raise RuntimeError("execution_not_confirmed")
            LOG.info(json.dumps({"event": "dispatch_execution_returned", "jobId": job_id,
                                 "httpStatus": response.status_code}))
            # The authenticated gateway atomically finalizes or releases the job.
            # A 409 means the lease was replaced or the task already resolved.
            self.processed += 1
        except Exception:
            # Never print HTTP exceptions: their text can contain tokens, bodies or URLs.
            LOG.warning(json.dumps({"event": "dispatch_execution_uncertain", "jobId": job_id}))
            self.database.rpc("fiscal_dispatcher_release", job_id, lease, "execution_unconfirmed", 30)
        return True

    def run(self):
        while not self.stop.is_set():
            try:
                worked = self.tick()
            except Exception:
                self.last_error = True
                worked = False
                LOG.error('{"event":"dispatch_poll_failed"}')
            if not worked:
                self.stop.wait(self.settings.poll_seconds)


def health_server(consumer):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/health", "/ready"):
                self.send_error(404)
                return
            ready = consumer.last_poll > 0 and not consumer.last_error and time.monotonic() - consumer.last_poll < consumer.settings.lease_seconds + 30
            body = json.dumps({"service": "fiscal-dispatcher", "version": __version__,
                               "environment": consumer.settings.environment,
                               "status": "ready" if ready else "starting", "processed": consumer.processed}).encode()
            self.send_response(200 if self.path == "/health" or ready else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    return ThreadingHTTPServer(("0.0.0.0", consumer.settings.port), Handler)


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = Settings.from_environment()
    with httpx.Client() as client:
        consumer = Consumer(settings, Database(settings.database_url), client)
        server = health_server(consumer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: consumer.stop.set())
        LOG.info(json.dumps({"event": "dispatcher_started", "version": __version__, "environment": settings.environment}))
        try:
            consumer.run()
        finally:
            server.shutdown()
            server.server_close()
        # Preserve SIGTERM's conventional exit status after graceful cleanup.
        # EasyPanel versions using on-failure must restart a health-stopped daemon.
        if consumer.stop.is_set():
            raise SystemExit(143)


if __name__ == "__main__":
    main()
