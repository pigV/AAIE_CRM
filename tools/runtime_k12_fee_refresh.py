"""Managed December official tuition worker. Staging accepts fixture files only."""
from __future__ import annotations

import argparse
import html
import http.client
import ipaddress
import json
import os
import re
import socket
import sqlite3
import ssl
import sys
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

LIMIT = 4 * 1024 * 1024
FIXTURE_TYPES = {".pdf": "application/pdf", ".html": "text/html", ".txt": "text/plain"}


def read_official_source(url):
    """Read one administrator-approved HTTPS URL. Do not follow redirects."""
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in {None,443} or parsed.fragment):
        raise ValueError("Invalid approved school fee URL")
    records = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    if not records or any(not ipaddress.ip_address(record[4][0]).is_global for record in records):
        raise ValueError("School fee URL must resolve only to public addresses")
    resolved = records[0][4][0]
    # Keep TLS hostname verification against the approved hostname while pinning the address.
    class PinnedHTTPS(http.client.HTTPSConnection):
        def connect(self):
            with_socket = socket.create_connection((resolved, 443), self.timeout)
            try:
                self.sock = self._context.wrap_socket(with_socket, server_hostname=self.host)
            except BaseException:
                with_socket.close()
                raise

    with_socket = PinnedHTTPS(parsed.hostname, timeout=12, context=ssl.create_default_context())
    try:
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        with_socket.request("GET", path, headers={"Accept":"application/pdf,text/html,text/plain",
                                                  "User-Agent":"AAIE CRM International Tuition"})
        response = with_socket.getresponse()
        if response.status != 200:
            raise OSError(f"Official fee source returned HTTP {response.status}")
        raw = response.read(LIMIT + 1)
        mime = response.getheader("Content-Type","").split(";")[0].lower()
    finally:
        with_socket.close()
    if len(raw) > LIMIT:
        raise ValueError("Official fee source too large")
    return raw, mime


def official_text(url):
    return decode_official_document(*read_official_source(url))


def collect_official_fee(url, year, *, read=read_official_source):
    from revenue.k12_school_fee_discovery import LANDINGS, PublishedFeeDocument, discover_fee_pdf, verify_fee_pdf

    raw, mime = read(url)
    if len(raw) > LIMIT:
        raise ValueError("Official fee source too large")
    if url not in LANDINGS:
        return decode_official_document(raw, mime)
    if mime != "text/html":
        raise ValueError("School fee landing page did not serve HTML")
    pdf_url = discover_fee_pdf(url, raw.decode("utf-8", errors="replace"), year)
    if not pdf_url:
        return PublishedFeeDocument(url, "")
    raw_pdf, pdf_mime = read(pdf_url)
    if pdf_mime != "application/pdf":
        raise ValueError("School fee publication did not serve PDF")
    text = decode_official_document(raw_pdf, pdf_mime)
    return PublishedFeeDocument(pdf_url, text if verify_fee_pdf(url, text, year) else "")


def decode_official_document(raw, mime):
    if len(raw) > LIMIT:
        raise ValueError("Official fee source too large")
    if mime == "application/pdf":
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
        try:
            pdf = PdfReader(BytesIO(raw))
            if pdf.is_encrypted or len(pdf.pages) > 40:
                raise ValueError("Unsupported school fee PDF")
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
        except PdfReadError as exc:
            raise ValueError("Unreadable official fee PDF") from exc
    if mime not in {"text/html","text/plain"}:
        raise ValueError("Unsupported school fee content")
    if mime == "text/plain":
        return raw.decode("utf-8")
    cleaned = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", " ", raw.decode("utf-8", errors="replace"))
    return html.unescape(re.sub(r"(?s)<[^>]+>", " ", cleaned))


def configured_authority_schools(settings):
    from revenue.k12_authority_fee_sources import AUTHORITY_URLS

    if not isinstance(settings, dict):
        raise ValueError("Invalid K12 authority school settings")
    result = {}
    for state, school_ids in settings.items():
        if (
            state not in AUTHORITY_URLS or not isinstance(school_ids, list)
            or any(type(school) is not int or school <= 0 for school in school_ids)
            or len(set(school_ids)) != len(school_ids)
        ):
            raise ValueError("Invalid K12 authority school settings")
        result[state] = set(school_ids)
    return result


def staging_fee_fetch(fixture_root, sources, authority_schools, *, year=None):
    from collections import defaultdict
    from revenue.k12_authority_fee_sources import AUTHORITY_URLS
    from revenue.k12_school_fee_discovery import LANDINGS

    fixture_stems = defaultdict(set)
    for school, url in sources.items():
        fixture_stems[url].add(str(school))
    for state in authority_schools:
        fixture_stems[AUTHORITY_URLS[state]] = {f"authority-{state}"}

    def read_fixture(url, extensions):
        matches = [
            candidate for stem in fixture_stems[url] for suffix in extensions
            if (candidate := fixture_root / f"{stem}{suffix}").exists()
        ]
        if len(matches) != 1:
            raise ValueError("Expected one local tuition fixture per source")
        fixture, = matches
        if fixture.resolve() != fixture or not fixture.is_file():
            raise ValueError("Tuition fixture must be a regular local file")
        with fixture.open("rb") as stream:
            return stream.read(LIMIT + 1), FIXTURE_TYPES[fixture.suffix]

    def fetch(url):
        if url in LANDINGS:
            def read(discovered):
                return read_fixture(url, (".html",) if discovered == url else (".pdf",))
            return collect_official_fee(url, year, read=read)
        return decode_official_document(*read_fixture(url, FIXTURE_TYPES))

    return fetch


def tick(config, now, *, fixture_dir=None):
    from business_write_gate import Gate
    from revenue.k12_fee_refresh import december_window, refresh
    from revenue.repository import RevenueRepository

    window = december_window(now)
    if not window:
        return []
    year, _ = window
    config.check_current()
    path = config.root/"config"/"k12-tuition-sources.json"
    if not path.is_file():
        return []
    selected = json.loads(path.read_text(encoding="utf-8"))
    actor = selected["actor_user_id"]
    sources = {int(key): url for key,url in selected.get("schools", {}).items()}
    authority_schools = configured_authority_schools(selected.get("authority_schools", {}))
    if type(actor) is not int or actor<=0 or any(school<=0 or not isinstance(url,str) for school,url in sources.items()):
        raise ValueError("Invalid K12 tuition source settings")
    if config.mode == "staging":
        if fixture_dir is None or not fixture_dir.resolve().is_relative_to(config.root):
            raise RuntimeError("Staging may read only a local tuition fixture")
        fetch = staging_fee_fetch(fixture_dir.resolve(), sources, authority_schools, year=year)

        admission = None
    else:
        if fixture_dir is not None:
            raise RuntimeError("Production does not accept fixtures")
        admission = Gate(config.db, config.root/"config/business-write-gate")
        def fetch(url):
            return collect_official_fee(url, year)

    from contextlib import closing, nullcontext
    if admission and admission.status()["state"] != "OPEN":
        return []
    with closing(sqlite3.connect(config.db.as_uri()+"?mode=rw", uri=True)) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if not db.execute("""SELECT 1 FROM users u JOIN roles r ON r.id=u.role_id
                           WHERE u.id=? AND u.is_active=1 AND u.deleted_at IS NULL AND r.name='Admin'""",
                          (actor,)).fetchone():
            raise ValueError("The tuition refresh requires a configured active Admin")
        return refresh(RevenueRepository(db), today=now, sources=sources, fetch=fetch,
                       actor=actor, simulation=config.mode=="staging", authority_schools=authority_schools,
                       allow_write=admission.operation if admission else nullcontext)


def process_manual_requests(config, *, fixture_dir=None):
    from contextlib import closing, contextmanager, nullcontext
    from datetime import timezone
    from business_write_gate import Gate, MaintenanceError
    from revenue.k12_fee_refresh import refresh_school_on_demand
    from revenue.k12_tuition_requests import complete, processing, request_year
    from revenue.repository import RevenueRepository
    from revenue.school_commission_pilot import read_pilot_policy

    config.check_current()
    simulation = config.mode == "staging"
    if simulation:
        if fixture_dir is None or not fixture_dir.resolve().is_relative_to(config.root):
            raise RuntimeError("Staging may read only a local tuition fixture")
    elif fixture_dir is not None:
        raise RuntimeError("Production does not accept fixtures")
    gate = None if simulation else Gate(config.db, config.root/"config/business-write-gate")
    if gate and gate.status()["state"] != "OPEN":
        return []

    def permitted(connection, actor):
        row = connection.execute("""SELECT u.id,r.name AS role_name
              FROM users u JOIN roles r ON r.id=u.role_id
              WHERE u.id=? AND u.is_active=1 AND u.deleted_at IS NULL""", (actor,)).fetchone()
        policy = read_pilot_policy(config.root, "rehearsal" if simulation else "production")
        return bool(row and policy.allows(dict(row), "reminders"))

    @contextmanager
    def write(connection, actor):
        with gate.operation() if gate else nullcontext():
            if not permitted(connection, actor):
                raise PermissionError("Manual tuition authority changed")
            yield

    results = []
    with processing(config.root) as pending, closing(sqlite3.connect(config.db.as_uri()+"?mode=rw",uri=True)) as db:
        repo = RevenueRepository(db)
        path = config.root/"config/k12-tuition-sources.json"
        settings = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        sources = {int(key): url for key,url in settings.get("schools", {}).items()}
        authorities = configured_authority_schools(settings.get("authority_schools", {}))
        for item in pending:
            request = json.loads(item.read_text(encoding="utf-8"))
            school, year, actor, key = (request[k] for k in ("school_id", "year", "actor", "request_id"))
            if (type(school) is not int or school < 1 or request_year(year) != year or type(actor) is not int
                    or not re.fullmatch(r"[0-9a-f]{32}", key) or item.name != f"{school}-{year}.json"):
                raise ValueError("Invalid manual tuition request")
            try:
                if permitted(db, actor):
                    fetch = (staging_fee_fetch(fixture_dir.resolve(), sources, authorities, year=year) if simulation
                             else lambda url: collect_official_fee(url, year))
                    result = refresh_school_on_demand(
                        repo, school_id=school, year=year, sources=sources, fetch=fetch, actor=actor,
                        simulation=simulation, authority_schools=authorities, request_id=key,
                        allow_write=lambda: write(db, actor),
                    )
                else:
                    result = {"status": "forbidden"}
            except MaintenanceError:
                break
            except PermissionError:
                result = {"status": "forbidden"}
            result = {**result, "school_id": school, "year": year,
                      "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            complete(config.root, item, request, result)
            results.append(result)
    return results


def main(argv=None):
    from runtime_configuration import RuntimeConfiguration

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--fixtures", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--watch", action="store_true", help="Check hourly. December jobs deduplicate by school and week.")
    mode.add_argument("--manual-requests", action="store_true", help="Process requests from the annual school fee page")
    args = parser.parse_args(argv)
    config = RuntimeConfiguration.load(args.config,source_root=ROOT)
    if config.mode != os.environ.get("AAIE_CRM_ENV"):
        raise RuntimeError("Explicit managed runtime identity required")
    config.require_ready()
    if args.manual_requests:
        rows = process_manual_requests(config, fixture_dir=args.fixtures)
        if rows:
            print(json.dumps(rows,ensure_ascii=False),flush=True)
        return
    while True:
        try:
            rows = tick(config,datetime.now(ZoneInfo("Australia/Melbourne")).date(),fixture_dir=args.fixtures)
        except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
            if not args.watch:
                raise
            print(f"K12 tuition refresh: {type(exc).__name__}",flush=True)
        else:
            if rows:
                print(json.dumps(rows,ensure_ascii=False),flush=True)
        if not args.watch:
            return
        time.sleep(3600)


if __name__ == "__main__":
    main()
