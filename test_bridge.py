import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bridge


class FakePOP3:
    def __init__(self, messages: list[tuple[str, bytes]]):
        self.messages = messages
        self.deleted: list[int] = []
        self.user_arg = None
        self.pass_arg = None

    def user(self, username: str) -> bytes:
        self.user_arg = username
        return b"+OK"

    def pass_(self, password: str) -> bytes:
        self.pass_arg = password
        return b"+OK"

    def uidl(self):
        lines = [f"{i + 1} {uidl}".encode("ascii") for i, (uidl, _) in enumerate(self.messages)]
        return b"+OK", lines, 0

    def list(self):
        lines = [f"{i + 1} {len(raw)}".encode("ascii") for i, (_, raw) in enumerate(self.messages)]
        return b"+OK", lines, 0

    def retr(self, num: int):
        _, raw = self.messages[num - 1]
        return b"+OK", raw.splitlines(), len(raw)

    def dele(self, num: int):
        self.deleted.append(num)
        raise AssertionError("Bridge must NEVER call POP3 DELE!")

    def quit(self):
        return b"+OK"


class FakeIMAP:
    def __init__(self, existing_msg_ids: set[str] | None = None):
        self.existing_msg_ids = existing_msg_ids or set()
        self.created: list[str] = []
        self.appended: list[tuple[str, str, str, bytes]] = []
        self.labeled: list[tuple[str, str]] = []
        self.next_uid = 100
        self.login_args = None

    def login(self, user: str, password: str):
        self.login_args = (user, password)
        return "OK", [b"Logged in"]

    def create(self, mailbox: str):
        self.created.append(mailbox)
        return "OK", [b"Created"]

    def list(self):
        return "OK", [
            rb'(\HasNoChildren) "/" "INBOX"',
            rb'(\All \HasNoChildren) "/" "[Gmail]/&U,BTFw-"',
        ]

    def select(self, mailbox: str, readonly: bool = False):
        return "OK", [b"1"]

    def uid(self, cmd: str, *args):
        if cmd == "SEARCH":
            # args: (None, 'HEADER', 'Message-ID', '"<id>"')
            target = args[-1].strip('"')
            if target in self.existing_msg_ids:
                return "OK", [b"42"]
            return "OK", [b""]
        if cmd == "STORE":
            uid, _, labels = args
            self.labeled.append((uid, labels))
            return "OK", [b"Stored"]
        raise AssertionError(f"Unexpected UID command: {cmd} {args}")

    def append(self, mailbox: str, flags: str, date_time: str, message: bytes):
        self.appended.append((mailbox, flags, date_time, message))
        uid = self.next_uid
        self.next_uid += 1
        return "OK", [f"[APPENDUID 1 {uid}] (Success)".encode("ascii")]

    def logout(self):
        return "BYE", [b"Logout"]


class BridgeTests(unittest.TestCase):
    def test_normalize_ntu_user(self):
        self.assertEqual(bridge.normalize_ntu_user("b01234567@ntu.edu.tw", "msa.ntu.edu.tw"), "b01234567")
        self.assertEqual(bridge.normalize_ntu_user("b01234567", "msa.ntu.edu.tw"), "b01234567")
        self.assertEqual(bridge.normalize_ntu_user("user@example.com", "mail.example.com"), "user@example.com")

    def test_config_from_env_empty_label_uses_default(self):
        env = {
            "NTU_USER": "b01234567",
            "NTU_PASS": "pw",
            "GMAIL_USER": "user@example.com",
            "GMAIL_APP_PASSWORD": "app",
            "GMAIL_LABEL": "",
        }
        with mock.patch.dict("os.environ", env, clear=True):
            cfg = bridge.config_from_env()
        self.assertEqual(cfg.gmail_label, "NTU")

        env["GMAIL_LABEL"] = "none"
        with mock.patch.dict("os.environ", env, clear=True):
            cfg = bridge.config_from_env()
        self.assertEqual(cfg.gmail_label, "")

    def test_encode_mutf7(self):
        self.assertEqual(bridge.encode_mutf7("NTU"), "NTU")
        self.assertEqual(bridge.encode_mutf7("A&B"), "A&-B")
        self.assertTrue(bridge.encode_mutf7("臺大信箱").startswith("&"))
        self.assertTrue(bridge.encode_mutf7("臺大信箱").endswith("-"))

    def test_select_batch_first_run_modes(self):
        msgs = [(i + 1, f"u{i + 1}") for i in range(10)]
        batch, skip, is_bf = bridge.select_batch(msgs, set(), True, "0", 50)
        self.assertEqual(batch, [])
        self.assertEqual(len(skip), 10)
        self.assertTrue(is_bf)

        batch, skip, is_bf = bridge.select_batch(msgs, set(), True, "3", 50)
        self.assertEqual([u for _, u in batch], ["u8", "u9", "u10"])
        self.assertEqual(skip, [f"u{i}" for i in range(1, 8)])
        self.assertTrue(is_bf)

        batch, skip, is_bf = bridge.select_batch(msgs, set(), True, "all", 4)
        self.assertEqual([u for _, u in batch], ["u10", "u9", "u8", "u7"])
        self.assertEqual(skip, [])

    def test_heartbeat_logic(self):
        now = dt.datetime(2026, 12, 15, 0, 0, tzinfo=dt.timezone.utc)
        recent = {"last_heartbeat_at": "2026-12-01T00:00:00+00:00"}
        stale = {"last_heartbeat_at": "2026-11-10T00:00:00+00:00"}
        self.assertFalse(bridge.needs_heartbeat(recent, now, 30))
        self.assertTrue(bridge.needs_heartbeat(stale, now, 30))

    def test_run_sync_end_to_end_and_dedup(self):
        m1 = b"From: a@ntu.edu.tw\r\nDate: Mon, 14 Dec 2026 10:00:00 +0800\r\nMessage-ID: <m1@ntu>\r\n\r\nHello 1"
        m2 = b"From: b@ntu.edu.tw\r\nDate: Tue, 15 Dec 2026 11:00:00 +0800\r\nMessage-ID: <m2@ntu>\r\n\r\nHello 2"
        m3 = b"From: c@ntu.edu.tw\r\nMessage-ID: <m3@ntu>\r\n\r\n" + (b"x" * 2000)

        fake_pop = FakePOP3([("u1", m1), ("u2", m2), ("u3", m3)])
        fake_imap = FakeIMAP(existing_msg_ids={"<m1@ntu>"})

        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            cfg = bridge.Config(
                ntu_user="b01234567",
                ntu_pass="secret",
                gmail_user="user@example.com",
                gmail_app_password="abcd efgh ijkl mnop",
                gmail_label="NTU",
                initial_backfill="all",
                max_message_bytes=1024,
                state_file=state_path,
            )

            with (
                mock.patch("bridge.poplib.POP3_SSL", return_value=fake_pop),
                mock.patch("bridge.imaplib.IMAP4_SSL", return_value=fake_imap),
            ):
                summary = bridge.run_sync(cfg)

            self.assertEqual(summary["imported"], 1)  # m2
            self.assertEqual(summary["deduped"], 1)  # m1 already in Gmail
            self.assertEqual(summary["oversized"], 1)  # m3 > 1024
            self.assertEqual(fake_pop.deleted, [])
            self.assertEqual(fake_imap.login_args, ("user@example.com", "abcdefghijklmnop"))
            self.assertEqual(len(fake_imap.appended), 1)
            self.assertEqual(fake_imap.appended[0][0], "INBOX")
            self.assertEqual(fake_imap.appended[0][1], "(\\Seen)")  # backfill marked read
            self.assertEqual(fake_imap.labeled, [("100", '("NTU")')])

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(set(saved["seen_uidls"]), {"u1", "u2", "u3"})
            self.assertIn("u3", saved["skipped_oversized"])


if __name__ == "__main__":
    unittest.main()
