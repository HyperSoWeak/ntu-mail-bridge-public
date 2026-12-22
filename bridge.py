#!/usr/bin/env python3
"""Read-only POP3 -> Gmail IMAP bridge (designed for NTU Mail).

Strictly read-only on POP3 (never calls DELE). Appends new messages to Gmail
via IMAP4_SSL while preserving original Date timestamps and applying a label.
Zero third-party dependencies (Python 3.12+ stdlib only).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import email.parser
import email.policy
import email.utils
import imaplib
import json
import os
import poplib
import re
import ssl
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_POP3_HOST = "msa.ntu.edu.tw"
DEFAULT_POP3_PORT = 995
DEFAULT_IMAP_HOST = "imap.gmail.com"
DEFAULT_IMAP_PORT = 993
DEFAULT_GMAIL_LABEL = "NTU"
DEFAULT_INITIAL_BACKFILL = "50"
DEFAULT_BATCH_LIMIT = 50
DEFAULT_MAX_MESSAGE_BYTES = 24 * 1024 * 1024  # Safe margin under Gmail's 25 MB limit
DEFAULT_HEARTBEAT_DAYS = 30
STATE_VERSION = 1

APPENDUID_RE = re.compile(rb"\[APPENDUID\s+\d+\s+(\d+)\]")
LIST_LINE_RE = re.compile(rb'^\((?P<flags>[^)]*)\)\s+"?(?P<delim>[^"\s]+)"?\s+(?P<name>.+)$')


@dataclass(frozen=True)
class Config:
    ntu_user: str
    ntu_pass: str
    gmail_user: str
    gmail_app_password: str
    pop3_host: str = DEFAULT_POP3_HOST
    pop3_port: int = DEFAULT_POP3_PORT
    imap_host: str = DEFAULT_IMAP_HOST
    imap_port: int = DEFAULT_IMAP_PORT
    gmail_label: str = DEFAULT_GMAIL_LABEL
    skip_inbox: bool = False
    initial_backfill: str = DEFAULT_INITIAL_BACKFILL
    mark_backfill_read: bool = True
    batch_limit: int = DEFAULT_BATCH_LIMIT
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    dedup_via_imap: bool = True
    state_file: Path = Path("state.json")
    heartbeat_days: int = DEFAULT_HEARTBEAT_DAYS
    dry_run: bool = False


def parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def normalize_ntu_user(raw_user: str, pop3_host: str) -> str:
    user = raw_user.strip()
    if "@" in user and pop3_host.lower().endswith(".ntu.edu.tw"):
        local, domain = user.split("@", 1)
        if domain.lower() == "ntu.edu.tw":
            return local.strip()
    return user


def encode_mutf7(text: str) -> str:
    """Encode a Unicode mailbox name to IMAP Modified UTF-7 (RFC 3501 Section 5.1.3)."""
    result: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        raw = "".join(buf).encode("utf-16-be")
        b64 = base64.b64encode(raw).decode("ascii").rstrip("=").replace("/", ",")
        result.append(f"&{b64}-")
        buf.clear()

    for ch in text:
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            flush()
            result.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(result)


def quote_imap_mailbox(name: str) -> str:
    encoded = encode_mutf7(name)
    escaped = encoded.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def parse_internal_date(raw_bytes: bytes) -> str:
    """Extract Date header as IMAP INTERNALDATE; fallback to current UTC time."""
    try:
        headers = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(raw_bytes)
        date_val = headers.get("Date")
        if date_val:
            parsed = email.utils.parsedate_to_datetime(str(date_val))
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
                return imaplib.Time2Internaldate(parsed.timestamp())
    except Exception:
        pass
    return imaplib.Time2Internaldate(time.time())


def extract_message_id(raw_bytes: bytes) -> str | None:
    try:
        headers = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(raw_bytes)
        msg_id = headers.get("Message-ID")
        if not msg_id:
            return None
        cleaned = str(msg_id).strip()
        if not cleaned or any(c in cleaned for c in ("\r", "\n", '"')):
            return None
        if not cleaned.isascii():
            return None
        return cleaned
    except Exception:
        return None


def load_state(path: Path) -> tuple[dict[str, Any], bool]:
    if not path.exists():
        return {
            "version": STATE_VERSION,
            "seen_uidls": [],
            "skipped_oversized": {},
            "last_sync_at": None,
            "last_heartbeat_at": None,
        }, True
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("version", STATE_VERSION)
    data.setdefault("seen_uidls", [])
    data.setdefault("skipped_oversized", {})
    data.setdefault("last_sync_at", None)
    data.setdefault("last_heartbeat_at", None)
    return data, False


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def needs_heartbeat(state: dict[str, Any], now: dt.datetime, heartbeat_days: int) -> bool:
    if heartbeat_days <= 0:
        return False
    ref = state.get("last_heartbeat_at") or state.get("last_sync_at")
    if not ref:
        return True
    try:
        last_dt = dt.datetime.fromisoformat(ref)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=dt.timezone.utc)
        return (now - last_dt) >= dt.timedelta(days=heartbeat_days)
    except ValueError:
        return True


def select_batch(
    pop_messages: list[tuple[int, str]],
    seen_set: set[str],
    is_first_run: bool,
    initial_backfill: str,
    batch_limit: int,
) -> tuple[list[tuple[int, str]], list[str], bool]:
    """Return (messages_to_import, uidls_to_mark_seen_without_import, is_backfill_batch).

    pop_messages is ordered oldest -> newest (matching POP3 message numbers 1..N).
    """
    if is_first_run:
        mode = initial_backfill.strip().lower()
        if mode == "0":
            return [], [uidl for _, uidl in pop_messages], True
        if mode == "all":
            unseen = [(num, uidl) for num, uidl in pop_messages if uidl not in seen_set]
            # Process newest first so recent emails arrive immediately during large backfills.
            batch = list(reversed(unseen))[:batch_limit]
            return batch, [], True
        try:
            keep_n = max(0, int(mode))
        except ValueError as exc:
            raise ValueError(f"Invalid INITIAL_BACKFILL value: {initial_backfill!r}") from exc
        if keep_n == 0:
            return [], [uidl for _, uidl in pop_messages], True
        if len(pop_messages) > keep_n:
            skip_part = pop_messages[:-keep_n]
            target_part = pop_messages[-keep_n:]
        else:
            skip_part = []
            target_part = pop_messages
        skip_uidls = [uidl for _, uidl in skip_part]
        # Import newest up to batch_limit first; remaining target_part stay unseen for next run.
        batch = list(reversed(target_part))[:batch_limit] if len(target_part) > batch_limit else target_part
        return batch, skip_uidls, True

    unseen = [(num, uidl) for num, uidl in pop_messages if uidl not in seen_set]
    if len(unseen) > batch_limit:
        # Prioritize newest messages so urgent mail is never stuck behind a backlog.
        return list(reversed(unseen))[:batch_limit], [], False
    return unseen, [], False


def find_all_mail_box(imap: imaplib.IMAP4_SSL) -> str | None:
    status, lines = imap.list()
    if status != "OK" or not lines:
        return None
    for raw in lines:
        if not raw:
            continue
        match = LIST_LINE_RE.match(raw)
        if not match:
            continue
        flags = match.group("flags")
        if b"\\All" in flags:
            name = match.group("name").strip()
            return name.decode("ascii", errors="replace")
    return None


def ensure_gmail_label(imap: imaplib.IMAP4_SSL, label: str) -> str:
    quoted = quote_imap_mailbox(label)
    status, data = imap.create(quoted)
    if status == "OK":
        print(f"Created Gmail label: {label}")
    else:
        # ALREADYEXISTS is expected and safe to ignore.
        msg = b" ".join(d for d in (data or []) if isinstance(d, bytes))
        if b"ALREADYEXISTS" not in msg.upper() and b"EXISTS" not in msg.upper():
            # Verify via LIST/SELECT before failing.
            st_sel, _ = imap.select(quoted, readonly=True)
            if st_sel != "OK":
                raise RuntimeError(f"Failed to create or select Gmail label {label!r}: {msg!r}")
    return quoted


def imap_has_message_id(imap: imaplib.IMAP4_SSL, all_mail_box: str | None, msg_id: str) -> bool:
    if not all_mail_box:
        return False
    status, _ = imap.select(all_mail_box, readonly=True)
    if status != "OK":
        return False
    status, data = imap.uid("SEARCH", None, "HEADER", "Message-ID", f'"{msg_id}"')
    if status != "OK" or not data or not data[0]:
        return False
    return bool(data[0].strip())


def append_to_gmail(
    imap: imaplib.IMAP4_SSL,
    raw_bytes: bytes,
    label: str,
    quoted_label: str,
    skip_inbox: bool,
    mark_read: bool,
) -> None:
    flags = "(\\Seen)" if mark_read else ""
    internal_date = parse_internal_date(raw_bytes)
    target_box = quoted_label if skip_inbox else "INBOX"
    status, resp = imap.append(target_box, flags, internal_date, raw_bytes)
    if status != "OK":
        raise RuntimeError(f"IMAP APPEND to {target_box} failed: {resp!r}")

    if not skip_inbox and label:
        joined = b" ".join(r for r in (resp or []) if isinstance(r, bytes))
        match = APPENDUID_RE.search(joined)
        if not match:
            print(f"Warning: APPENDUID not returned for INBOX append; label {label!r} not applied.")
            return
        uid = match.group(1).decode("ascii")
        st_sel, _ = imap.select("INBOX", readonly=False)
        if st_sel != "OK":
            raise RuntimeError("Failed to select INBOX to apply Gmail label.")
        st_lbl, lbl_resp = imap.uid("STORE", uid, "+X-GM-LABELS", f"({quoted_label})")
        if st_lbl != "OK":
            raise RuntimeError(f"Failed to apply Gmail label {label!r} to UID {uid}: {lbl_resp!r}")


def check_connectivity(pop3_host: str, pop3_port: int, imap_host: str, imap_port: int) -> int:
    ctx = ssl.create_default_context()
    ok = True

    print(f"Checking POP3_SSL connectivity to {pop3_host} port {pop3_port} ...")
    try:
        pop = poplib.POP3_SSL(pop3_host, pop3_port, timeout=20, context=ctx)
        welcome = pop.getwelcome().decode("utf-8", errors="replace")
        cipher = pop.sock.cipher() if hasattr(pop, "sock") and pop.sock else None
        print(f"  POP3 OK: {welcome} (TLS: {cipher[0] if cipher else 'unknown'})")
        pop.quit()
    except Exception as exc:
        print(f"  POP3 FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        ok = False

    print(f"Checking IMAP4_SSL connectivity to {imap_host} port {imap_port} ...")
    try:
        imap = imaplib.IMAP4_SSL(imap_host, imap_port, ssl_context=ctx, timeout=20)
        welcome = (imap.welcome or b"").decode("utf-8", errors="replace")
        print(f"  IMAP OK: {welcome}")
        imap.logout()
    except Exception as exc:
        print(f"  IMAP FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        ok = False

    return 0 if ok else 1


def run_sync(cfg: Config) -> dict[str, int | bool]:
    now = dt.datetime.now(dt.timezone.utc)
    state, is_first_run = load_state(cfg.state_file)
    seen_list: list[str] = list(state["seen_uidls"])
    seen_set: set[str] = set(seen_list)
    skipped_oversized: dict[str, int] = dict(state["skipped_oversized"])

    ctx = ssl.create_default_context()
    print(f"Connecting to POP3 {cfg.pop3_host} port {cfg.pop3_port} as {cfg.ntu_user} ...")
    pop = poplib.POP3_SSL(cfg.pop3_host, cfg.pop3_port, timeout=30, context=ctx)
    imap: imaplib.IMAP4_SSL | None = None

    imported = 0
    deduped = 0
    oversized = 0
    marked_initial = 0
    state_changed = False
    saved = False

    try:
        pop.user(cfg.ntu_user)
        pop.pass_(cfg.ntu_pass)

        _, uidl_lines, _ = pop.uidl()
        pop_messages: list[tuple[int, str]] = []
        for raw in uidl_lines:
            parts = raw.decode("ascii", errors="replace").split(None, 1)
            if len(parts) == 2:
                pop_messages.append((int(parts[0]), parts[1].strip()))

        _, list_lines, _ = pop.list()
        sizes: dict[int, int] = {}
        for raw in list_lines:
            parts = raw.decode("ascii", errors="replace").split()
            if len(parts) >= 2:
                sizes[int(parts[0])] = int(parts[1])

        print(f"POP3 mailbox has {len(pop_messages)} messages; {len(seen_set)} already seen.")

        batch, skip_uidls, is_backfill = select_batch(
            pop_messages=pop_messages,
            seen_set=seen_set,
            is_first_run=is_first_run,
            initial_backfill=cfg.initial_backfill,
            batch_limit=cfg.batch_limit,
        )

        if skip_uidls:
            for uidl in skip_uidls:
                if uidl not in seen_set:
                    seen_set.add(uidl)
                    seen_list.append(uidl)
                    marked_initial += 1
            state_changed = True
            print(f"Initial run: marked {marked_initial} older messages as seen without importing.")

        if batch:
            print(f"Queued {len(batch)} message(s) for sync (dry_run={cfg.dry_run}).")
            if not cfg.dry_run:
                imap = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port, ssl_context=ctx, timeout=30)
                app_pw = cfg.gmail_app_password.replace(" ", "")
                imap.login(cfg.gmail_user, app_pw)
                quoted_label = ensure_gmail_label(imap, cfg.gmail_label) if cfg.gmail_label else ""
                all_mail_box = find_all_mail_box(imap) if cfg.dedup_via_imap else None

                for msg_num, uidl in batch:
                    msg_size = sizes.get(msg_num, 0)
                    if msg_size > cfg.max_message_bytes:
                        print(f"Skipping oversized message #{msg_num} ({msg_size} bytes > {cfg.max_message_bytes}).")
                        skipped_oversized[uidl] = msg_size
                        seen_set.add(uidl)
                        seen_list.append(uidl)
                        oversized += 1
                        state_changed = True
                        continue

                    _, msg_lines, _ = pop.retr(msg_num)
                    raw_bytes = b"\r\n".join(msg_lines) + b"\r\n"

                    if len(raw_bytes) > cfg.max_message_bytes:
                        print(f"Skipping oversized retrieved message #{msg_num} ({len(raw_bytes)} bytes).")
                        skipped_oversized[uidl] = len(raw_bytes)
                        seen_set.add(uidl)
                        seen_list.append(uidl)
                        oversized += 1
                        state_changed = True
                        continue

                    msg_id = extract_message_id(raw_bytes)
                    if cfg.dedup_via_imap and msg_id and imap_has_message_id(imap, all_mail_box, msg_id):
                        print(f"Message #{msg_num} already exists in Gmail (Message-ID dedup); marking seen.")
                        seen_set.add(uidl)
                        seen_list.append(uidl)
                        deduped += 1
                        state_changed = True
                        continue

                    mark_read = is_backfill and cfg.mark_backfill_read
                    append_to_gmail(
                        imap=imap,
                        raw_bytes=raw_bytes,
                        label=cfg.gmail_label,
                        quoted_label=quoted_label,
                        skip_inbox=cfg.skip_inbox,
                        mark_read=mark_read,
                    )
                    seen_set.add(uidl)
                    seen_list.append(uidl)
                    imported += 1
                    state_changed = True
                    print(f"Imported message #{msg_num} ({len(raw_bytes)} bytes).")
            else:
                for msg_num, uidl in batch:
                    print(f"[dry-run] Would import message #{msg_num} (size={sizes.get(msg_num, 0)} bytes, uidl={uidl[:12]}...)")
        else:
            print("No new messages to import.")

        # Prune UIDLs that no longer exist on the POP3 server to keep state.json compact.
        current_uidls = {uidl for _, uidl in pop_messages}
        pruned_list = [u for u in seen_list if u in current_uidls]
        if len(pruned_list) != len(seen_list):
            seen_list = pruned_list
            skipped_oversized = {k: v for k, v in skipped_oversized.items() if k in current_uidls}
            state_changed = True

        if not cfg.dry_run:
            now_iso = now.isoformat()
            if state_changed:
                state["seen_uidls"] = seen_list
                state["skipped_oversized"] = skipped_oversized
                state["last_sync_at"] = now_iso
                state["last_heartbeat_at"] = now_iso
                save_state(cfg.state_file, state)
                saved = True
            elif needs_heartbeat(state, now, cfg.heartbeat_days):
                state["seen_uidls"] = seen_list
                state["skipped_oversized"] = skipped_oversized
                state["last_heartbeat_at"] = now_iso
                save_state(cfg.state_file, state)
                state_changed = True
                saved = True
                print("Updated heartbeat timestamp to prevent scheduled workflow inactivity disable.")

    finally:
        # Persist partial progress if an exception aborted mid-batch before normal save.
        if not saved and not cfg.dry_run and state_changed and cfg.state_file:
            state["seen_uidls"] = seen_list
            state["skipped_oversized"] = skipped_oversized
            state["last_sync_at"] = now.isoformat()
            save_state(cfg.state_file, state)
        try:
            pop.quit()
        except Exception:
            pass
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass

    summary = {
        "imported": imported,
        "deduped": deduped,
        "oversized": oversized,
        "marked_initial": marked_initial,
        "state_changed": state_changed,
    }
    print(f"Done: {json.dumps(summary)}")
    return summary


def config_from_env(dry_run: bool = False, state_file: str | None = None) -> Config:
    pop3_host = os.environ.get("POP3_HOST", "").strip() or DEFAULT_POP3_HOST
    pop3_port = int(os.environ.get("POP3_PORT", "").strip() or DEFAULT_POP3_PORT)
    imap_host = os.environ.get("IMAP_HOST", "").strip() or DEFAULT_IMAP_HOST
    imap_port = int(os.environ.get("IMAP_PORT", "").strip() or DEFAULT_IMAP_PORT)

    raw_ntu_user = os.environ.get("NTU_USER", "").strip()
    ntu_pass = os.environ.get("NTU_PASS", "")
    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD", "")

    missing = [
        name
        for name, val in [
            ("NTU_USER", raw_ntu_user),
            ("NTU_PASS", ntu_pass),
            ("GMAIL_USER", gmail_user),
            ("GMAIL_APP_PASSWORD", gmail_app_password),
        ]
        if not val
    ]
    if missing:
        raise SystemExit(f"Missing required environment variables: {', '.join(missing)}")

    raw_label = os.environ.get("GMAIL_LABEL", "").strip()
    if raw_label.lower() == "none":
        gmail_label = ""
    else:
        gmail_label = raw_label or DEFAULT_GMAIL_LABEL

    return Config(
        ntu_user=normalize_ntu_user(raw_ntu_user, pop3_host),
        ntu_pass=ntu_pass,
        gmail_user=gmail_user,
        gmail_app_password=gmail_app_password,
        pop3_host=pop3_host,
        pop3_port=pop3_port,
        imap_host=imap_host,
        imap_port=imap_port,
        gmail_label=gmail_label,
        skip_inbox=parse_bool(os.environ.get("SKIP_INBOX"), default=False),
        initial_backfill=os.environ.get("INITIAL_BACKFILL", "").strip() or DEFAULT_INITIAL_BACKFILL,
        mark_backfill_read=parse_bool(os.environ.get("MARK_BACKFILL_READ"), default=True),
        batch_limit=int(os.environ.get("BATCH_LIMIT", "").strip() or DEFAULT_BATCH_LIMIT),
        max_message_bytes=int(os.environ.get("MAX_MESSAGE_BYTES", "").strip() or DEFAULT_MAX_MESSAGE_BYTES),
        dedup_via_imap=parse_bool(os.environ.get("DEDUP_VIA_IMAP"), default=True),
        state_file=Path(state_file or os.environ.get("STATE_FILE", "state.json")),
        heartbeat_days=int(os.environ.get("HEARTBEAT_DAYS", "").strip() or DEFAULT_HEARTBEAT_DAYS),
        dry_run=dry_run or parse_bool(os.environ.get("DRY_RUN"), default=False),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only POP3 to Gmail IMAP bridge.")
    parser.add_argument(
        "--check-connectivity",
        action="store_true",
        help="Only test TLS connectivity to POP3 and IMAP servers (no credentials required).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List messages that would be synced without modifying Gmail or state.json.",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Path to state.json (overrides STATE_FILE env var).",
    )
    args = parser.parse_args(argv)

    if args.check_connectivity:
        pop3_host = os.environ.get("POP3_HOST", "").strip() or DEFAULT_POP3_HOST
        pop3_port = int(os.environ.get("POP3_PORT", "").strip() or DEFAULT_POP3_PORT)
        imap_host = os.environ.get("IMAP_HOST", "").strip() or DEFAULT_IMAP_HOST
        imap_port = int(os.environ.get("IMAP_PORT", "").strip() or DEFAULT_IMAP_PORT)
        return check_connectivity(pop3_host, pop3_port, imap_host, imap_port)

    cfg = config_from_env(dry_run=args.dry_run, state_file=args.state_file)
    run_sync(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
