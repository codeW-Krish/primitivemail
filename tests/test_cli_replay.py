#!/usr/bin/env python3
"""Tests for the ``primitive emails replay`` command.

All tests mock subprocess.run and the install-path / .env so they
never touch the real filesystem outside tmp_path or make real HTTP
calls.
"""

import importlib.util
import json
import os
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_CLI_PATH = Path(__file__).parent.parent / "cli" / "primitive"
_SPEC = importlib.util.spec_from_loader(
    "primitive_cli",
    SourceFileLoader("primitive_cli", str(_CLI_PATH)),
)
primitive_cli = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(primitive_cli)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_WINDOWS = sys.platform == "win32"


def _make_entry(
    seq,
    id_,
    domain,
    *,
    from_addr="a@x.com",
    received_at="2026-01-01T00:00:00Z",
    subject="test",
    extra=None,
):
    entry = {
        "seq": seq,
        "id": id_,
        "received_at": received_at,
        "domain": domain,
        "from": f'"{from_addr}" <{from_addr}>',
        "from_address": from_addr,
        "to": f"inbox@{domain}",
        "subject": subject,
        "path": f"{domain}/{id_}.json",
        "attachment_count": 0,
        "attachment_names": [],
    }
    if extra:
        entry.update(extra)
    return entry


def _make_canonical(
    id_,
    *,
    smtp_from="sender@example.com",
    smtp_rcpt=None,
    body_text=None,
    parsed_status="complete",
):
    """On-disk canonical shape (flat, no ``email`` wrapper)."""
    return {
        "id": id_,
        "received_at": "2026-01-01T00:00:00Z",
        "headers": {
            "message_id": f"<{id_}@mx.example.com>",
            "subject": "test",
            "from": "Sender <sender@example.com>",
            "to": "inbox@ex.com",
            "date": "Thu, 1 Jan 2026 00:00:00 +0000",
        },
        "smtp": {
            "helo": "mx.sender.com",
            "mail_from": smtp_from,
            "rcpt_to": smtp_rcpt or ["inbox@ex.com"],
        },
        "auth": {"spf": "pass", "dkim": "pass", "dmarc": "pass"},
        "parsed": {
            "body_text": body_text or "hello world",
            "status": parsed_status,
        },
    }


def _seed_maildata(tmp_path, entries_and_bodies):
    """Write journal entries and per-domain canonical JSON + .eml files.

    entries_and_bodies: list of (entry_dict, canonical_dict_or_None).
    Each entry that has a canonical also gets a minimal .eml file.
    """
    maildata = tmp_path / "maildata"
    maildata.mkdir()
    journal = maildata / "emails.jsonl"
    with open(journal, "w", encoding="utf-8") as fh:
        for entry, canonical in entries_and_bodies:
            fh.write(json.dumps(entry) + "\n")
            if canonical is not None:
                domain_dir = maildata / entry["domain"]
                domain_dir.mkdir(parents=True, exist_ok=True)
                (domain_dir / f"{entry['id']}.json").write_text(
                    json.dumps(canonical),
                )
                # Write a minimal .eml so replay can read it
                (domain_dir / f"{entry['id']}.eml").write_text(
                    f"From: sender@example.com\r\nSubject: test\r\n\r\nhello\r\n",
                )
    return maildata


def _seed_install_dir(
    tmp_path, *, url="http://localhost:9000/hook", secret="test-secret-1234"
):
    """Create a temp install dir with a .env containing webhook config."""
    install_dir = tmp_path / "primitivemail"
    install_dir.mkdir()
    (install_dir / ".env").write_text(
        f"EVENT_WEBHOOK_URL={url}\nEVENT_WEBHOOK_SECRET={secret}\n",
    )
    return install_dir


def _run_cli(maildata, argv, *, install_dir=None, capsys=None):
    """Invoke primitive_cli.main() with argv; return (exit_code, out, err).

    Patches get_install_path when install_dir is provided so the CLI
    reads the fake .env instead of the real one on disk.
    """
    full_argv = ["primitive", "--path", str(maildata)] + list(argv)

    def _run():
        with _patch_install_path(install_dir):
            with _patch_object(sys, "argv", full_argv):
                try:
                    primitive_cli.main()
                    return 0
                except SystemExit as e:
                    return int(e.code or 0)

    code = _run()
    out, err = capsys.readouterr()
    return code, out, err


def _patch_install_path(install_dir):
    """Monkey-patch get_install_path if install_dir is given."""
    if install_dir is not None:
        return _patch_object(
            primitive_cli,
            "get_install_path",
            lambda: install_dir,
        )
    # Return a no-op context manager when no patch is needed
    return _nullcontext()


class _nullcontext:
    """Minimal no-op context manager (3.7 compat)."""

    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def _patch_object(obj, name, value):
    """Return a simple context manager that patches *obj.name* to *value*."""

    class _Patcher:
        def __enter__(self2):
            self2.orig = getattr(obj, name, None)
            setattr(obj, name, value)
            return value

        def __exit__(self2, *exc):
            if self2.orig is not None:
                setattr(obj, name, self2.orig)
            else:
                delattr(obj, name)
            return False

    return _Patcher()


def _mock_curl(status_code, body=""):
    """Return a MagicMock whose stdout r"""  # noqa: E501 (fixes string splitting)
    stdout = f"{body}\x1e{status_code}" if body else f"\x1e{status_code}"
    return MagicMock(returncode=0, stdout=stdout)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestReplayDryRun:
    """``--dry-run`` prints the signed payload and exits 0."""

    def test_dry_run_by_seq(self, tmp_path, capsys):
        entries = [
            (
                _make_entry(
                    1, "20260101T000001Z-aaa11111", "ex.com", from_addr="a@x.com"
                ),
                _make_canonical("20260101T000001Z-aaa11111"),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay", "1", "--dry-run"],
            install_dir=install_dir,
            capsys=capsys,
        )
        assert code == 0, f"dry-run exited {code}: stderr={err!r}"
        assert "URL:" in out, out
        assert "Primitive-Signature:" in out, out
        assert "X-Webhook-Id:" in out, out
        assert "--- payload ---" in out, out
        # Verify the payload is valid JSON
        payload_line = out.partition("--- payload ---")[2].strip()
        payload = json.loads(payload_line)
        assert payload["event"] == "email.received"
        assert payload["email"]["smtp"]["mail_from"] == "sender@example.com"


class TestReplayMissingConfig:
    """Replay without a configured .env exits 1 with a clear message."""

    def test_no_webhook_config(self, tmp_path, capsys):
        entries = [
            (
                _make_entry(1, "20260101T000001Z-aaa11111", "ex.com"),
                _make_canonical("20260101T000001Z-aaa11111"),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = tmp_path / "primitivemail"
        install_dir.mkdir()  # no .env
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay", "1"],
            install_dir=install_dir,
            capsys=capsys,
        )
        assert code == 1, f"expected exit 1, got {code}"
        assert "not configured" in err, err
        assert "EVENT_WEBHOOK_URL" in err, err
        assert "EVENT_WEBHOOK_SECRET" in err, err


class TestReplayResolveBySeq:
    """Replay by seq number reads the journal and POSTs a signed webhook."""

    def test_resolve_by_seq_success(self, tmp_path, capsys):
        entries = [
            (
                _make_entry(
                    1,
                    "20260101T000001Z-aaa11111",
                    "ex.com",
                    from_addr="a@x.com",
                    subject="first",
                ),
                _make_canonical("20260101T000001Z-aaa11111"),
            ),
            (
                _make_entry(
                    2,
                    "20260101T000002Z-bbb22222",
                    "ex.com",
                    from_addr="b@x.com",
                    subject="second",
                ),
                _make_canonical("20260101T000002Z-bbb22222"),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        mock = _mock_curl(200, '{"ok":true}')
        with _patch_object(
            primitive_cli.subprocess, "run", MagicMock(return_value=mock)
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", "2"],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 0, f"exit {code}: stderr={err!r}"
        assert "Delivered (HTTP 200) for" in out, out


class TestReplayResolveById:
    """Replay by full canonical id."""

    def test_resolve_by_id(self, tmp_path, capsys):
        eid = "20260101T000001Z-aaa11111"
        entries = [
            (_make_entry(1, eid, "ex.com"), _make_canonical(eid)),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        mock = _mock_curl(200)
        with _patch_object(
            primitive_cli.subprocess, "run", MagicMock(return_value=mock)
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", eid],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 0, f"exit {code}: stderr={err!r}"
        assert eid in out, out


class TestReplayLatest:
    """--latest resolves the most recent journal entry."""

    def test_latest_replays_last_entry(self, tmp_path, capsys):
        entries = [
            (
                _make_entry(1, "20260101T000001Z-aaa11111", "ex.com"),
                _make_canonical("20260101T000001Z-aaa11111"),
            ),
            (
                _make_entry(2, "20260101T000002Z-bbb22222", "ex.com"),
                _make_canonical("20260101T000002Z-bbb22222"),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        mock = _mock_curl(200)
        with _patch_object(
            primitive_cli.subprocess, "run", MagicMock(return_value=mock)
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", "--latest"],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 0, f"exit {code}: stderr={err!r}"
        assert "bbb22222" in out, f"expected most recent id in {out!r}"


class TestReplayCorruptCanonical:
    """Unreadable canonical JSON exits 5."""

    def test_corrupt_canonical_exits_5(self, tmp_path, capsys):
        eid = "20260101T000001Z-aaa11111"
        entries = [
            (_make_entry(1, eid, "ex.com"), None),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        # Overwrite the canonical with garbage
        domain_dir = maildata / "ex.com"
        domain_dir.mkdir(parents=True, exist_ok=True)
        (domain_dir / f"{eid}.json").write_text("not valid json{{{")
        install_dir = _seed_install_dir(tmp_path)
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay", eid],
            install_dir=install_dir,
            capsys=capsys,
        )
        assert code == 5, f"expected exit 5, got {code}"
        assert "could not read" in err or "corrupt" in err.lower(), err


class TestReplayMissingEml:
    """Replay exits 1 when the .eml file does not exist."""

    def test_missing_eml_exits_1(self, tmp_path, capsys):
        eid = "20260101T000001Z-aaa11111"
        entries = [
            (_make_entry(1, eid, "ex.com"), None),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        # Write canonical but NOT .eml
        domain_dir = maildata / "ex.com"
        domain_dir.mkdir(parents=True, exist_ok=True)
        (domain_dir / f"{eid}.json").write_text(
            json.dumps(_make_canonical(eid)),
        )
        install_dir = _seed_install_dir(tmp_path)
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay", eid],
            install_dir=install_dir,
            capsys=capsys,
        )
        assert code == 1, f"expected exit 1, got {code}"
        assert "raw .eml not found" in err, err


class TestReplayInvalidSelector:
    """Invalid or conflicting arguments exit 2."""

    def test_missing_selector_and_no_latest(self, tmp_path, capsys):
        maildata = _seed_maildata(tmp_path, [])
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay"],
            capsys=capsys,
        )
        assert code == 2, f"expected exit 2, got {code}"
        assert "provide a selector" in err, err

    def test_selector_and_latest_conflict(self, tmp_path, capsys):
        maildata = _seed_maildata(tmp_path, [])
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay", "1", "--latest"],
            capsys=capsys,
        )
        assert code == 2, f"expected exit 2, got {code}"
        assert "mutually exclusive" in err, err


class TestReplayJsonOutput:
    """--json emits a machine-readable result object."""

    def test_json_output_on_success(self, tmp_path, capsys):
        entries = [
            (
                _make_entry(1, "20260101T000001Z-aaa11111", "ex.com"),
                _make_canonical("20260101T000001Z-aaa11111"),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        mock = _mock_curl(200, '{"ok":true}')
        with _patch_object(
            primitive_cli.subprocess, "run", MagicMock(return_value=mock)
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", "1", "--json"],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 0, f"exit {code}: stderr={err!r}"
        result = json.loads(out.strip())
        assert result["ok"] is True
        assert result["id"] == "20260101T000001Z-aaa11111"
        assert result["status_code"] == 200
        assert "event_id" in result


class TestReplayForceGuard:
    """--force actually blocks (or permits) replay based on parsed status."""

    def test_blocks_incomplete_without_force(self, tmp_path, capsys):
        """Replay without --force exits 1 when parsed.status is not complete."""
        eid = "20260101T000001Z-aaa11111"
        canonical = _make_canonical(eid, parsed_status="failed")
        entries = [(_make_entry(1, eid, "ex.com"), canonical)]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay", "1"],
            install_dir=install_dir,
            capsys=capsys,
        )
        assert code == 1, f"expected exit 1, got {code}"
        assert "not 'complete'" in err, err
        assert "--force" in err, err

    def test_force_allows_incomplete(self, tmp_path, capsys):
        """--force permits replay when parsed.status is not complete."""
        eid = "20260101T000001Z-aaa11111"
        canonical = _make_canonical(eid, parsed_status="incomplete")
        entries = [(_make_entry(1, eid, "ex.com"), canonical)]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        mock = _mock_curl(200)
        with _patch_object(
            primitive_cli.subprocess, "run", MagicMock(return_value=mock)
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", "1", "--force"],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 0, f"exit {code}: stderr={err!r}"
        assert "Delivered" in out, out


class TestReplayJsonFailure:
    """--json on delivery failure exits non-zero so $? checks work."""

    def test_json_failure_exits_4(self, tmp_path, capsys):
        """--json with HTTP error exits 4 but still prints JSON."""
        eid = "20260101T000001Z-aaa11111"
        entries = [
            (
                _make_entry(1, eid, "ex.com"),
                _make_canonical(eid),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        mock = _mock_curl(500)
        with _patch_object(
            primitive_cli.subprocess, "run", MagicMock(return_value=mock)
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", "1", "--json"],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 4, f"expected exit 4, got {code}"
        result = json.loads(out.strip())
        assert result["ok"] is False
        assert result["status_code"] == 500


class TestReplayHttpError:
    """Non-2xx HTTP response exits 4 with an error message."""

    def test_http_404_exits_4(self, tmp_path, capsys):
        entries = [
            (
                _make_entry(1, "20260101T000001Z-aaa11111", "ex.com"),
                _make_canonical("20260101T000001Z-aaa11111"),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        mock = _mock_curl(404)
        with _patch_object(
            primitive_cli.subprocess, "run", MagicMock(return_value=mock)
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", "1"],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 4, f"expected exit 4, got {code}"
        assert "HTTP 404" in err, err


class TestReplayCurlError:
    """Network/transport errors exit 4."""

    def test_curl_network_error(self, tmp_path, capsys):
        entries = [
            (
                _make_entry(1, "20260101T000001Z-aaa11111", "ex.com"),
                _make_canonical("20260101T000001Z-aaa11111"),
            ),
        ]
        maildata = _seed_maildata(tmp_path, entries)
        install_dir = _seed_install_dir(tmp_path)
        with _patch_object(
            primitive_cli.subprocess,
            "run",
            MagicMock(side_effect=OSError("connection refused")),
        ):
            code, out, err = _run_cli(
                maildata,
                ["emails", "replay", "1"],
                install_dir=install_dir,
                capsys=capsys,
            )
        assert code == 4, f"expected exit 4, got {code}"
        assert "connection refused" in err, err


class TestReplayNonExistentMaildata:
    """Replay with no maildata directory exits 1."""

    def test_no_maildata(self, tmp_path, capsys):
        maildata = tmp_path / "maildata"  # don't create it
        code, out, err = _run_cli(
            maildata,
            ["emails", "replay", "1"],
            capsys=capsys,
        )
        assert code == 1, f"expected exit 1, got {code}"
        assert "No maildata directory" in err, err
