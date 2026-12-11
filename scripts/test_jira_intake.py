#!/usr/bin/env python3
"""Tests for jira-intake.py using a non-identifying Jira XML export fixture."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import textwrap
import unittest


HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE / "jira-intake.py"
FIXTURE = HERE / "fixtures" / "jira-export-sample.xml"
spec = importlib.util.spec_from_file_location("jira_intake", MODULE_PATH)
intake = importlib.util.module_from_spec(spec)
spec.loader.exec_module(intake)


def run_main(*args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = intake.main(list(args))
    return code, out.getvalue(), err.getvalue()


APPROVED_TASKS = textwrap.dedent(
    """
    [[refinement]]
    id = "R1"
    text = "The warning appears on the edit form only."
    approved_by = "owner"
    approved_at = "2026-11-01"

    [[assumption]]
    id = "A1"
    text = "Retired means status code V or Y."

    [[question]]
    id = "Q1"
    text = "Does this supersede an earlier ticket?"
    blocking = true
    resolution = "No; confirmed by owner."

    [[task]]
    id = "T1"
    project = "demo-backend"
    title = "Expose retired flag"
    outcome = "API reports whether the replacement widget is retired."
    acceptance = ["Flag is true for retired widgets."]
    approved_by = "owner"
    approved_at = "2026-11-01"

    [[task]]
    id = "T2"
    project = "demo-frontend"
    title = "Show retired warning"
    outcome = "Edit form shows the soft warning."
    acceptance = ["Warning is non-blocking.", "Text matches the ticket."]
    depends_on = ["T1"]
    refinements = ["R1"]
    approved_by = "owner"
    approved_at = "2026-11-01"
    """
)


class ParseExportTests(unittest.TestCase):
    def test_extracts_identity_and_original_text(self):
        ticket = intake.parse_export(FIXTURE.read_bytes())
        self.assertEqual(ticket["key"], "DEMO-7")
        self.assertEqual(ticket["url"], "https://jira.example.invalid/browse/DEMO-7")
        self.assertEqual(ticket["summary"], "Warn when a widget is retired")
        self.assertEqual(ticket["type"], "Story")
        self.assertEqual(ticket["parent"], "DEMO-1")
        self.assertEqual(ticket["status"], "To Do")
        self.assertIn('soft warning: "Replacement widget is retired"', ticket["description_html"])
        self.assertEqual(
            ticket["description_text"],
            'If the replacement widget is retired then soft warning: "Replacement widget is retired"\n\n'
            "Handled with catalog changes.",
        )
        self.assertEqual(ticket["acceptance_criteria_text"], "Warning is non-blocking.")
        self.assertEqual(ticket["custom_fields"]["Epic Link"], ["[EP] Demo Epic"])
        self.assertIn("at Mon Oct 19 21:31:34 UTC 2026", ticket["export_generated"])

    def test_rejects_multi_item_export(self):
        data = FIXTURE.read_text().replace("</item>", "</item><item><key>X-1</key></item>")
        with self.assertRaisesRegex(intake.IntakeError, "exactly one"):
            intake.parse_export(data.encode())


class IntakeFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gitignore").write_text(".local/\n")
        self.out = self.root / ".local" / "intake"

    def tearDown(self):
        self.tmp.cleanup()

    def init(self):
        code, out, err = run_main(
            "init", str(FIXTURE), "--dir", str(self.out), "--access-path", "owner-supplied XML export"
        )
        self.assertEqual(code, 0, err)
        return self.out / "DEMO-7"

    def test_init_retains_private_verbatim_source_and_provenance(self):
        ticket_dir = self.init()
        self.assertEqual((ticket_dir / "source.xml").read_bytes(), FIXTURE.read_bytes())
        source = json.loads((ticket_dir / "source.json").read_text())
        self.assertEqual(source["ticket"]["key"], "DEMO-7")
        self.assertEqual(source["provenance"]["access_path"], "owner-supplied XML export")
        self.assertEqual(source["provenance"]["sha256"], intake.sha256(FIXTURE.read_bytes()))
        self.assertEqual(stat.S_IMODE((ticket_dir / "source.xml").stat().st_mode), 0o600)
        draft = (ticket_dir / "intake.toml").read_text()
        self.assertIn('key = "DEMO-7"', draft)
        self.assertIn("Warning is non-blocking.", draft)

    def test_init_refuses_tracked_destination(self):
        code, _, err = run_main(
            "init", str(FIXTURE), "--dir", str(self.root / "intake"), "--access-path", "owner export"
        )
        self.assertEqual(code, 1)
        self.assertIn("not ignored by Git", err)

    def test_init_requires_access_path(self):
        with self.assertRaises(SystemExit):
            run_main("init", str(FIXTURE), "--dir", str(self.out))

    def test_init_does_not_overwrite_existing_intake(self):
        self.init()
        code, _, err = run_main(
            "init", str(FIXTURE), "--dir", str(self.out), "--access-path", "owner export"
        )
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)

    def test_fresh_draft_has_no_approved_tasks(self):
        ticket_dir = self.init()
        code, _, err = run_main("check", str(ticket_dir / "intake.toml"))
        self.assertEqual(code, 1)
        self.assertIn("no tasks", err)

    def write_tasks(self, ticket_dir, extra):
        path = ticket_dir / "intake.toml"
        path.write_text(path.read_text() + extra)
        return path

    def test_check_passes_approved_decomposition(self):
        path = self.write_tasks(self.init(), APPROVED_TASKS)
        code, out, err = run_main("check", str(path))
        self.assertEqual(code, 0, err)
        self.assertIn("2 approved tasks", out)

    def test_check_reports_every_problem(self):
        bad = APPROVED_TASKS.replace('resolution = "No; confirmed by owner."', "")
        bad = bad.replace('depends_on = ["T1"]', 'depends_on = ["T9"]')
        bad = bad.replace('refinements = ["R1"]', 'refinements = ["A1"]')
        bad = bad.replace('approved_by = "owner"\napproved_at = "2026-11-01"\n\n[[task]]', "\n[[task]]", 1)
        path = self.write_tasks(self.init(), bad)
        code, _, err = run_main("check", str(path))
        self.assertEqual(code, 1)
        self.assertIn("Q1: blocking question is unresolved", err)
        self.assertIn("T2: unknown dependency T9", err)
        self.assertIn("T2: A1 is not an approved refinement", err)
        self.assertIn("T1: missing approved_by", err)

    def test_agent_record_without_manual_approval_is_discoverable_for_debrief(self):
        task = APPROVED_TASKS.split("[[task]]")[1].split("approved_by")[0]
        path = self.write_tasks(self.init(), "[[task]]" + task + 'generated_by = "intake-agent"\n'
                                '[[question]]\ntext = "Which wording is preferred?"\nblocking = false\n')
        code, out, err = run_main("record", str(path))
        self.assertEqual(code, 0, err)
        self.assertIn("jira.generated_by=intake-agent", out)
        body = (path.parent / "bodies/T1.md").read_text()
        self.assertIn("generated by intake-agent; audit at Ready for Test", body)
        self.assertIn("Which wording is preferred?", body)
        self.assertNotIn("approved by", body)
        path.write_text(path.read_text().replace("blocking = false", "blocking = true"))
        self.assertIn("blocking question is unresolved", run_main("record", str(path), "--apply")[2])

    def test_check_rejects_scalar_acceptance(self):
        bad = APPROVED_TASKS.replace(
            'acceptance = ["Flag is true for retired widgets."]',
            'acceptance = "Flag is true for retired widgets."',
        )
        path = self.write_tasks(self.init(), bad)
        code, _, err = run_main("record", str(path), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("T1: acceptance must be a nonempty list", err)

    def test_check_reports_missing_task_id(self):
        bad = APPROVED_TASKS.replace('id = "T1"\n', "", 1).replace('depends_on = ["T1"]', "")
        path = self.write_tasks(self.init(), bad)
        code, _, err = run_main("check", str(path))
        self.assertEqual(code, 1)
        self.assertIn("every task needs a nonempty string id", err)

    def test_record_rejects_task_ids_outside_the_private_body_directory(self):
        path = self.write_tasks(self.init(), APPROVED_TASKS.replace('"T1"', '"../outside"'))
        self.assertIn("not file paths", run_main("record", str(path))[2])
        self.assertFalse((path.parent / "outside.md").exists())

    def test_check_rejects_dependency_cycle(self):
        cyclic = APPROVED_TASKS.replace(
            'outcome = "API reports', 'depends_on = ["T2"]\noutcome = "API reports'
        )
        path = self.write_tasks(self.init(), cyclic)
        code, _, err = run_main("check", str(path))
        self.assertEqual(code, 1)
        self.assertIn("dependency cycle", err)

    def test_check_detects_changed_source(self):
        ticket_dir = self.init()
        path = self.write_tasks(ticket_dir, APPROVED_TASKS)
        os.chmod(ticket_dir / "source.xml", 0o600)
        (ticket_dir / "source.xml").write_bytes(FIXTURE.read_bytes() + b"\n")
        code, _, err = run_main("check", str(path))
        self.assertEqual(code, 1)
        self.assertIn("source.xml no longer matches", err)

    def test_record_dry_run_prints_traceable_commands_in_order(self):
        path = self.write_tasks(self.init(), APPROVED_TASKS)
        code, out, err = run_main("record", str(path))
        self.assertEqual(code, 0, err)
        first, second = out.index("Expose retired flag"), out.index("Show retired warning")
        self.assertLess(first, second)
        self.assertIn("--project demo-backend", out)
        self.assertIn("jira.key=DEMO-7", out)
        self.assertIn("--idempotency-key jira-DEMO-7-T2", out)
        self.assertIn("--blocked-by '<T1>'", out)
        self.assertFalse((path.parent / "recorded.json").exists())
        self.assertNotIn("Replacement widget is retired", out)
        self.assertNotIn("edit form only", out)

    def test_record_apply_creates_tasks_with_traceability(self):
        path = self.write_tasks(self.init(), APPROVED_TASKS)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "kata.log"
        fake = bin_dir / "kata"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"log = open({str(log)!r}, 'a')\n"
            "log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "log.close()\n"
            "n = sum(1 for _ in open(log.name))\n"
            "print(json.dumps({'issue': {'short_id': f'ab{n:02d}'}}))\n"
        )
        fake.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
        try:
            code, out, err = run_main("record", str(path), "--apply")
        finally:
            os.environ["PATH"] = old_path
        self.assertEqual(code, 0, err)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        body_path = Path(calls[1][calls[1].index("--body-file") + 1])
        self.assertEqual(stat.S_IMODE(body_path.stat().st_mode), 0o600)
        body = body_path.read_text()
        self.assertIn("DEMO-7", body)
        self.assertIn("https://jira.example.invalid/browse/DEMO-7", body)
        self.assertIn("- Warning is non-blocking.", body)
        self.assertIn("R1: The warning appears on the edit form only.", body)
        self.assertIn("demo-backend#ab01", calls[1])
        recorded = json.loads((path.parent / "recorded.json").read_text())
        self.assertEqual(recorded["tasks"], {"T1": "demo-backend#ab01", "T2": "demo-frontend#ab02"})
        self.assertIn("demo-frontend#ab02", out)

    def test_record_adopts_existing_task(self):
        adopted = APPROVED_TASKS.replace(
            'title = "Show retired warning"',
            'title = "Show retired warning"\nadopt = "demo-frontend#zz99"\n'
            'pull_request = "https://github.example.invalid/demo/frontend/pull/1"',
        )
        path = self.write_tasks(self.init(), adopted)
        code, out, err = run_main("record", str(path))
        self.assertEqual(code, 0, err)
        self.assertIn("kata meta set 'demo-frontend#zz99' jira.key DEMO-7", out)
        self.assertIn("kata comment 'demo-frontend#zz99' --body-file", out)
        self.assertNotIn("Show retired warning", out)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "kata.log"
        fake = bin_dir / "kata"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1] == 'create':\n"
            "    print(json.dumps({'issue': {'short_id': 'ab01'}}))\n"
        )
        fake.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
        try:
            code, out, err = run_main("record", str(path), "--apply")
        finally:
            os.environ["PATH"] = old_path
        self.assertEqual(code, 0, err)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([c[0] for c in calls if c[0] != "meta"], ["create", "edit", "comment"])
        edit_call = next(c for c in calls if c[0] == "edit")
        self.assertEqual(edit_call, ["edit", "demo-frontend#zz99", "--blocked-by", "demo-backend#ab01"])
        meta = {c[3]: c[4] for c in calls if c[0] == "meta"}
        self.assertEqual(meta["jira.key"], "DEMO-7")
        self.assertEqual(meta["jira.upstream_version"], "Wed, 8 Jul 2026 11:41:06 -0400")
        self.assertEqual(meta["jira.intake_task"], "T2")
        self.assertEqual(meta["jira.pull_request"], "https://github.example.invalid/demo/frontend/pull/1")
        body = Path(calls[-1][calls[-1].index("--body-file") + 1]).read_text()
        self.assertIn("R1: The warning appears on the edit form only.", body)
        self.assertIn("Blocked by: demo-backend#ab01", body)
        recorded = json.loads((path.parent / "recorded.json").read_text())
        self.assertEqual(recorded["tasks"], {"T1": "demo-backend#ab01", "T2": "demo-frontend#zz99"})
        self.assertIn("T2: adopted demo-frontend#zz99", out)

    def test_check_rejects_adopt_in_other_project(self):
        bad = APPROVED_TASKS.replace(
            'title = "Show retired warning"', 'title = "Show retired warning"\nadopt = "other#zz99"'
        )
        path = self.write_tasks(self.init(), bad)
        code, _, err = run_main("check", str(path))
        self.assertEqual(code, 1)
        self.assertIn("T2: adopt must be demo-frontend#<short id>", err)

    def test_record_refuses_failing_check(self):
        ticket_dir = self.init()
        code, _, err = run_main("record", str(ticket_dir / "intake.toml"), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("no tasks", err)


def make_collector_ticket(
    *,
    key="DEMO-7",
    summary="Warn when a widget is retired",
    status="To Do",
    priority="High",
    updated="2026-12-09T10:00:00Z",
    description_text='If the replacement widget is retired then soft warning: "Replacement widget is retired"\n\nHandled with catalog changes.',
    acceptance_criteria_text="Warning is non-blocking.",
    comments=None,
):
    if comments is None:
        comments = [
            {
                "id": "10",
                "author": "Alice Reviewer",
                "created": "2026-12-09T09:30:00Z",
                "body_text": "Confirming this applies to the edit view.",
            }
        ]
    return {
        "key": key,
        "id": "100",
        "url": f"https://jira.example.invalid/browse/{key}",
        "summary": summary,
        "type": "Story",
        "status": status,
        "priority": priority,
        "assignee": "Builder One",
        "reporter": "Owner One",
        "parent": "DEMO-1",
        "project": {"key": key.split("-", 1)[0], "name": "Demo"},
        "labels": ["catalog"],
        "created": "2026-10-19T12:09:03Z",
        "updated": updated,
        "site": "https://jira.example.invalid",
        "description_text": description_text,
        "acceptance_criteria_text": acceptance_criteria_text,
        "custom_fields": {"Epic Link": ["[EP] Demo Epic"]},
        "comments": comments,
    }


def make_collector_receipt(
    ticket,
    ticket_bytes,
    *,
    receipt_id="rcpt-0123456789abcdef01234567",
    observed_at="2026-12-09T10:05:00Z",
    upstream_version=None,
    markdown_bytes=None,
    attachments=None,
    cui=False,
    markings=None,
):
    key = ticket["key"]
    upstream_ver = ticket["updated"] if upstream_version is None else upstream_version
    raw_artifact = json.dumps({"key": key, "fields": {"summary": ticket["summary"]}}).encode("utf-8")
    art_sha = intake.sha256(raw_artifact)
    t_sha = intake.sha256(ticket_bytes)
    renditions = [
        {
            "role": "normalized-ticket",
            "sha256": t_sha,
            "byte_length": len(ticket_bytes),
            "mime": "application/json",
            "filename": f"{key}.ticket.json",
            "blob_path": f"blobs/sha256/{t_sha[:2]}/{t_sha}",
        }
    ]
    if markdown_bytes is not None:
        md_sha = intake.sha256(markdown_bytes)
        renditions.append(
            {
                "role": "markdown",
                "sha256": md_sha,
                "byte_length": len(markdown_bytes),
                "mime": "text/markdown",
                "filename": f"{key}.md",
                "blob_path": f"blobs/sha256/{md_sha[:2]}/{md_sha}",
            }
        )
    return (
        {
            "schema": "collector.receipt/v1",
            "receipt_id": receipt_id,
            "observed_at": observed_at,
            "scan_completeness": "complete",
            "origin": {
                "connector": "jira",
                "kind": "declared-remote",
                "system": "jira",
                "instance": "https://jira.example.invalid",
                "upstream_id": key,
                "upstream_version": upstream_ver,
                "locator": f"https://jira.example.invalid/browse/{key}",
            },
            "artifact": {
                "sha256": art_sha,
                "byte_length": len(raw_artifact),
                "mime": "application/json",
                "filename": f"{key}.json",
                "blob_path": f"blobs/sha256/{art_sha[:2]}/{art_sha}",
            },
            "renditions": renditions,
            "attachments": list(attachments or []),
            "handling": {
                "cui": cui,
                "markings": list(markings or []),
                "detected_banner": None,
                "source_scope": "restricted",
            },
            "metadata": {"issue_key": key, "status": ticket["status"]},
        },
        raw_artifact,
    )


class CollectorIntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        (self.root / ".gitignore").write_text(".local/\n")
        self.out = self.root / ".local" / "intake"

    def tearDown(self):
        self.tmp.cleanup()

    def write_bundle(self, name="bundle-v1", **ticket_kwargs):
        receipt_id = ticket_kwargs.pop("receipt_id", "rcpt-0123456789abcdef01234567")
        observed_at = ticket_kwargs.pop("observed_at", "2026-12-09T10:05:00Z")
        upstream_version = ticket_kwargs.pop("upstream_version", None)
        attachments = ticket_kwargs.pop("attachments", None)
        ticket = make_collector_ticket(**ticket_kwargs)
        ticket_bytes = (json.dumps(ticket, indent=2, sort_keys=True) + "\n").encode("utf-8")
        receipt, _ = make_collector_receipt(
            ticket,
            ticket_bytes,
            receipt_id=receipt_id,
            observed_at=observed_at,
            upstream_version=upstream_version,
            attachments=attachments,
        )
        bundle_dir = self.root / ".local" / name
        bundle_dir.mkdir(parents=True, exist_ok=True)
        (bundle_dir / "ticket.json").write_bytes(ticket_bytes)
        (bundle_dir / "collector-receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        return bundle_dir, ticket, receipt

    def store_in_bucket(self, bucket_dir, *, receipt_id, observed_at, **ticket_kwargs):
        ticket = make_collector_ticket(**ticket_kwargs)
        ticket_bytes = (json.dumps(ticket, indent=2, sort_keys=True) + "\n").encode("utf-8")
        md_bytes = f"# {ticket['key']}: {ticket['summary']}\n\n{ticket['description_text']}\n".encode("utf-8")
        receipt, raw_artifact = make_collector_receipt(
            ticket,
            ticket_bytes,
            receipt_id=receipt_id,
            observed_at=observed_at,
            markdown_bytes=md_bytes,
        )
        for blob_bytes in (raw_artifact, ticket_bytes, md_bytes):
            digest = intake.sha256(blob_bytes)
            blob_path = bucket_dir / "blobs" / "sha256" / digest[:2] / digest
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            blob_path.write_bytes(blob_bytes)
        receipts_dir = bucket_dir / "receipts"
        receipts_dir.mkdir(parents=True, exist_ok=True)
        (receipts_dir / f"{receipt_id}.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        idx_dir = bucket_dir / "index" / "by-upstream"
        idx_dir.mkdir(parents=True, exist_ok=True)
        idx_path = idx_dir / f"{ticket['key']}.json"
        if idx_path.exists():
            entry = json.loads(idx_path.read_text())
        else:
            entry = {
                "origin": {
                    "connector": "jira",
                    "system": "jira",
                    "instance": "https://jira.example.invalid",
                    "upstream_id": ticket["key"],
                },
                "latest_receipt_id": None,
                "history": [],
            }
        entry["history"].append(
            {
                "receipt_id": receipt_id,
                "observed_at": observed_at,
                "upstream_version": receipt["origin"]["upstream_version"],
                "artifact_sha256": receipt["artifact"]["sha256"],
                "scan_completeness": "complete",
            }
        )
        entry["latest_receipt_id"] = receipt_id
        idx_path.write_text(json.dumps(entry, indent=2, sort_keys=True) + "\n")
        return ticket, receipt

    def test_init_from_collector_bundle_retains_source_and_markdown(self):
        bundle_dir, ticket, receipt = self.write_bundle()
        code, out, err = run_main("init", "--collector-bundle", str(bundle_dir), "--dir", str(self.out))
        self.assertEqual(code, 0, err)
        ticket_dir = self.out / "DEMO-7"
        self.assertEqual(stat.S_IMODE((ticket_dir / "ticket.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((ticket_dir / "collector-receipt.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((ticket_dir / "source.md").stat().st_mode), 0o600)
        source = json.loads((ticket_dir / "source.json").read_text())
        self.assertEqual(source["ticket"]["key"], "DEMO-7")
        self.assertEqual(source["provenance"]["collector_receipt_id"], receipt["receipt_id"])
        self.assertEqual(source["provenance"]["upstream_version"], "2026-12-09T10:00:00Z")
        self.assertEqual(source["provenance"]["sha256"], intake.sha256((bundle_dir / "ticket.json").read_bytes()))
        md = (ticket_dir / "source.md").read_text()
        self.assertIn("# DEMO-7: Warn when a widget is retired", md)
        self.assertIn("Confirming this applies to the edit view.", md)
        draft = (ticket_dir / "intake.toml").read_text()
        self.assertIn('collector_receipt_id = "rcpt-0123456789abcdef01234567"', draft)
        self.assertIn('upstream_version = "2026-12-09T10:00:00Z"', draft)

    def test_init_from_collector_bucket_selects_latest_receipt(self):
        bucket_dir = self.root / ".local" / "bucket"
        self.store_in_bucket(
            bucket_dir,
            receipt_id="rcpt-111111111111111111111111",
            observed_at="2026-12-09T09:00:00Z",
            updated="2026-12-09T09:00:00Z",
            summary="Old summary",
        )
        self.store_in_bucket(
            bucket_dir,
            receipt_id="rcpt-222222222222222222222222",
            observed_at="2026-12-09T11:00:00Z",
            updated="2026-12-09T11:00:00Z",
            summary="Latest summary from bucket",
        )
        code, out, err = run_main(
            "init", "--collector-bucket", str(bucket_dir), "--key", "DEMO-7", "--dir", str(self.out)
        )
        self.assertEqual(code, 0, err)
        source = json.loads((self.out / "DEMO-7" / "source.json").read_text())
        self.assertEqual(source["ticket"]["summary"], "Latest summary from bucket")
        self.assertEqual(source["provenance"]["collector_receipt_id"], "rcpt-222222222222222222222222")
        self.assertEqual(source["provenance"]["upstream_version"], "2026-12-09T11:00:00Z")

    def test_init_rejects_collector_bundle_digest_mismatch(self):
        bundle_dir, _, _ = self.write_bundle()
        (bundle_dir / "ticket.json").write_bytes((bundle_dir / "ticket.json").read_bytes() + b"\n")
        code, _, err = run_main("init", "--collector-bundle", str(bundle_dir), "--dir", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("sha256", err.lower())
        self.assertFalse((self.out / "DEMO-7").exists())

    def test_record_collector_intake_includes_upstream_version_and_receipt_id(self):
        bundle_dir, _, receipt = self.write_bundle()
        code, _, err = run_main("init", "--collector-bundle", str(bundle_dir), "--dir", str(self.out))
        self.assertEqual(code, 0, err)
        path = self.out / "DEMO-7" / "intake.toml"
        path.write_text(path.read_text() + APPROVED_TASKS)

        code, out, err = run_main("record", str(path))
        self.assertEqual(code, 0, err)
        self.assertIn("jira.key=DEMO-7", out)
        self.assertIn("jira.upstream_version=2026-12-09T10:00:00Z", out)
        self.assertIn(f"collector.receipt_id={receipt['receipt_id']}", out)

    def test_refresh_renders_field_and_comment_diff_and_gates_reapproval(self):
        bundle_v1, _, _ = self.write_bundle(
            name="bundle-v1",
            receipt_id="rcpt-111111111111111111111111",
            updated="2026-12-09T10:00:00Z",
        )
        code, _, err = run_main("init", "--collector-bundle", str(bundle_v1), "--dir", str(self.out))
        self.assertEqual(code, 0, err)
        intake_path = self.out / "DEMO-7" / "intake.toml"
        intake_path.write_text(intake_path.read_text() + APPROVED_TASKS)
        code, _, err = run_main("check", str(intake_path))
        self.assertEqual(code, 0, err)

        bundle_v2, _, receipt_v2 = self.write_bundle(
            name="bundle-v2",
            receipt_id="rcpt-222222222222222222222222",
            observed_at="2026-12-10T12:00:00Z",
            updated="2026-12-10T11:55:00Z",
            acceptance_criteria_text="Warning is non-blocking and logged to audit trail.",
            comments=[
                {
                    "id": "10",
                    "author": "Alice Reviewer",
                    "created": "2026-12-09T09:30:00Z",
                    "body_text": "Confirming this applies to the edit view.",
                },
                {
                    "id": "11",
                    "author": "Product Owner",
                    "created": "2026-12-10T11:50:00Z",
                    "body_text": "Also log the warning event for compliance.",
                },
            ],
        )
        code, out, err = run_main("refresh", str(intake_path), "--collector-bundle", str(bundle_v2))
        self.assertEqual(code, 0, err)
        self.assertIn("re-approval", out.lower())

        ticket_dir = self.out / "DEMO-7"
        diff_md = (ticket_dir / "refresh-diff.md").read_text()
        self.assertEqual(stat.S_IMODE((ticket_dir / "refresh-diff.md").stat().st_mode), 0o600)
        self.assertIn("acceptance_criteria_text", diff_md)
        self.assertIn("Also log the warning event for compliance.", diff_md)
        refresh_info = json.loads((ticket_dir / "refresh.json").read_text())
        self.assertTrue(refresh_info["needs_reapproval"])
        self.assertIn("acceptance_criteria_text", refresh_info["changed_fields"])
        self.assertIn("comments", refresh_info["changed_fields"])
        self.assertEqual(refresh_info["comments_added"], 1)

        # Before human updates intake.toml, check and record must fail and request re-approval.
        code, _, err = run_main("check", str(intake_path))
        self.assertEqual(code, 1)
        self.assertIn("re-approv", err.lower())

        # Once human updates [ticket] provenance in intake.toml to acknowledge v2, check passes.
        new_source = json.loads((ticket_dir / "source.json").read_text())
        updated_toml = intake_path.read_text()
        updated_toml = updated_toml.replace(
            refresh_info["previous_sha256"], new_source["provenance"]["sha256"]
        ).replace(
            "rcpt-111111111111111111111111", receipt_v2["receipt_id"]
        ).replace(
            "2026-12-09T10:00:00Z", "2026-12-10T11:55:00Z"
        )
        intake_path.write_text(updated_toml)
        code, _, err = run_main("check", str(intake_path))
        self.assertEqual(code, 0, err)

    def test_refresh_non_material_revision_does_not_require_reapproval(self):
        bucket_dir = self.root / ".local" / "bucket"
        self.store_in_bucket(
            bucket_dir,
            receipt_id="rcpt-111111111111111111111111",
            observed_at="2026-12-09T09:00:00Z",
            updated="2026-12-09T09:00:00Z",
        )
        code, _, err = run_main(
            "init", "--collector-bucket", str(bucket_dir), "--key", "DEMO-7", "--dir", str(self.out)
        )
        self.assertEqual(code, 0, err)
        intake_path = self.out / "DEMO-7" / "intake.toml"
        intake_path.write_text(intake_path.read_text() + APPROVED_TASKS)

        # Store v2 in bucket with only updated timestamp changed (non-material noise).
        self.store_in_bucket(
            bucket_dir,
            receipt_id="rcpt-222222222222222222222222",
            observed_at="2026-12-09T12:00:00Z",
            updated="2026-12-09T12:00:00Z",
        )
        code, out, err = run_main("refresh", str(intake_path), "--collector-bucket", str(bucket_dir))
        self.assertEqual(code, 0, err)
        refresh_info = json.loads((self.out / "DEMO-7" / "refresh.json").read_text())
        self.assertFalse(refresh_info["needs_reapproval"])

        # check still passes without manual edit because no material fields changed.
        code, _, err = run_main("check", str(intake_path))
        self.assertEqual(code, 0, err)

    def test_repeated_refresh_does_not_bypass_pending_reapproval(self):
        bundle_v1, _, _ = self.write_bundle(
            name="bundle-v1",
            receipt_id="rcpt-111111111111111111111111",
            updated="2026-12-09T10:00:00Z",
        )
        code, _, err = run_main("init", "--collector-bundle", str(bundle_v1), "--dir", str(self.out))
        self.assertEqual(code, 0, err)
        intake_path = self.out / "DEMO-7" / "intake.toml"
        intake_path.write_text(intake_path.read_text() + APPROVED_TASKS)

        bundle_v2, _, _ = self.write_bundle(
            name="bundle-v2",
            receipt_id="rcpt-222222222222222222222222",
            observed_at="2026-12-10T12:00:00Z",
            updated="2026-12-10T11:55:00Z",
            summary="Warn and block when widget is retired",
        )
        code, _, err = run_main("refresh", str(intake_path), "--collector-bundle", str(bundle_v2))
        self.assertEqual(code, 0, err)
        # Running refresh a second time with the same v2 bundle before re-approving intake.toml
        # must still report needs_reapproval=True and keep check failing.
        code, _, err = run_main("refresh", str(intake_path), "--collector-bundle", str(bundle_v2))
        self.assertEqual(code, 0, err)
        refresh_info = json.loads((self.out / "DEMO-7" / "refresh.json").read_text())
        self.assertTrue(refresh_info["needs_reapproval"])
        code, _, err = run_main("check", str(intake_path))
        self.assertEqual(code, 1)
        self.assertIn("re-approv", err.lower())

    def test_rejects_traversal_in_receipt_id_or_blob_path(self):
        bucket_dir = self.root / ".local" / "bucket"
        bucket_dir.mkdir(parents=True)
        code, _, err = run_main(
            "init", "--collector-bucket", str(bucket_dir), "--receipt", "../../etc/passwd", "--dir", str(self.out)
        )
        self.assertEqual(code, 1)
        self.assertIn("invalid collector receipt_id", err.lower())

        bundle_dir, _, receipt = self.write_bundle()
        receipt["renditions"][0]["blob_path"] = "../../outside"
        (bundle_dir / "collector-receipt.json").write_text(json.dumps(receipt))
        code, _, err = run_main("init", "--collector-bundle", str(bundle_dir), "--dir", str(self.out))
        self.assertEqual(code, 1)
        self.assertIn("blob_path", err.lower())

    def test_record_after_reapproved_refresh_updates_existing_task_metadata(self):
        bundle_v1, _, receipt_v1 = self.write_bundle(
            name="bundle-v1",
            receipt_id="rcpt-111111111111111111111111",
            updated="2026-12-09T10:00:00Z",
        )
        code, _, err = run_main("init", "--collector-bundle", str(bundle_v1), "--dir", str(self.out))
        self.assertEqual(code, 0, err)
        intake_path = self.out / "DEMO-7" / "intake.toml"
        intake_path.write_text(intake_path.read_text() + APPROVED_TASKS)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "kata.log"
        fake = bin_dir / "kata"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1] == 'create':\n"
            "    print(json.dumps({'issue': {'short_id': 'ab01'}}))\n"
        )
        fake.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
        try:
            code, _, err = run_main("record", str(intake_path), "--apply")
            self.assertEqual(code, 0, err)

            bundle_v2, _, receipt_v2 = self.write_bundle(
                name="bundle-v2",
                receipt_id="rcpt-222222222222222222222222",
                observed_at="2026-12-10T12:00:00Z",
                updated="2026-12-10T11:55:00Z",
                summary="Warn and log when a widget is retired",
            )
            code, _, err = run_main("refresh", str(intake_path), "--collector-bundle", str(bundle_v2))
            self.assertEqual(code, 0, err)
            ticket_dir = self.out / "DEMO-7"
            refresh_info = json.loads((ticket_dir / "refresh.json").read_text())
            new_source = json.loads((ticket_dir / "source.json").read_text())
            intake_path.write_text(
                intake_path.read_text()
                .replace(refresh_info["previous_sha256"], new_source["provenance"]["sha256"])
                .replace(receipt_v1["receipt_id"], receipt_v2["receipt_id"])
                .replace("2026-12-09T10:00:00Z", "2026-12-10T11:55:00Z")
            )
            log.write_text("")
            code, out, err = run_main("record", str(intake_path), "--apply")
            self.assertEqual(code, 0, err)
            self.assertIn("updated metadata", out)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            meta_updates = {(c[2], c[3]): c[4] for c in calls if c[:2] == ["meta", "set"]}
            self.assertEqual(meta_updates[("demo-backend#ab01", "collector.receipt_id")], receipt_v2["receipt_id"])
            self.assertEqual(meta_updates[("demo-backend#ab01", "jira.upstream_version")], "2026-12-10T11:55:00Z")
        finally:
            os.environ["PATH"] = old_path

    def test_handling_only_refresh_preserves_reapproval_and_updates_meta_when_ticket_sha_unchanged(self):
        bundle_v1, ticket, receipt_v1 = self.write_bundle(
            name="bundle-v1",
            receipt_id="rcpt-111111111111111111111111",
            updated="2026-12-09T10:00:00Z",
        )
        code, _, err = run_main("init", "--collector-bundle", str(bundle_v1), "--dir", str(self.out))
        self.assertEqual(code, 0, err)
        intake_path = self.out / "DEMO-7" / "intake.toml"
        intake_path.write_text(intake_path.read_text() + APPROVED_TASKS)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "kata.log"
        fake = bin_dir / "kata"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1] == 'create':\n"
            "    print(json.dumps({'issue': {'short_id': 'ab01'}}))\n"
        )
        fake.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
        try:
            code, _, err = run_main("record", str(intake_path), "--apply")
            self.assertEqual(code, 0, err)

            # v2 has identical ticket.json bytes (same SHA-256), but CUI handling markings changed
            ticket_bytes = (bundle_v1 / "ticket.json").read_bytes()
            receipt_v2, _ = make_collector_receipt(
                ticket,
                ticket_bytes,
                receipt_id="rcpt-222222222222222222222222",
                observed_at="2026-12-10T12:00:00Z",
                cui=True,
                markings=["CUI//SP-PRVCY"],
            )
            bundle_v2 = self.root / ".local" / "bundle-v2-handling"
            bundle_v2.mkdir(parents=True)
            (bundle_v2 / "ticket.json").write_bytes(ticket_bytes)
            (bundle_v2 / "collector-receipt.json").write_text(json.dumps(receipt_v2, indent=2, sort_keys=True) + "\n")

            # First and second refresh must both keep needs_reapproval=True even though ticket.json SHA is unchanged
            code, _, err = run_main("refresh", str(intake_path), "--collector-bundle", str(bundle_v2))
            self.assertEqual(code, 0, err)
            code, _, err = run_main("refresh", str(intake_path), "--collector-bundle", str(bundle_v2))
            self.assertEqual(code, 0, err)
            refresh_info = json.loads((self.out / "DEMO-7" / "refresh.json").read_text())
            self.assertTrue(refresh_info["needs_reapproval"])
            self.assertIn("handling", refresh_info["changed_fields"])
            code, _, err = run_main("check", str(intake_path))
            self.assertEqual(code, 1)

            # Acknowledge the new receipt in intake.toml and verify record updates collector.receipt_id
            intake_path.write_text(
                intake_path.read_text().replace(receipt_v1["receipt_id"], receipt_v2["receipt_id"])
            )
            log.write_text("")
            code, out, err = run_main("record", str(intake_path), "--apply")
            self.assertEqual(code, 0, err)
            self.assertIn("updated metadata", out)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            meta_updates = {(c[2], c[3]): c[4] for c in calls if c[:2] == ["meta", "set"]}
            self.assertEqual(meta_updates[("demo-backend#ab01", "collector.receipt_id")], receipt_v2["receipt_id"])
        finally:
            os.environ["PATH"] = old_path

    def test_record_partial_failure_during_refresh_sync_retries_remaining_tasks(self):
        bundle_v1, _, receipt_v1 = self.write_bundle(
            name="bundle-v1",
            receipt_id="rcpt-111111111111111111111111",
            updated="2026-12-09T10:00:00Z",
        )
        code, _, err = run_main("init", "--collector-bundle", str(bundle_v1), "--dir", str(self.out))
        self.assertEqual(code, 0, err)
        intake_path = self.out / "DEMO-7" / "intake.toml"
        intake_path.write_text(intake_path.read_text() + APPROVED_TASKS)

        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        log = self.root / "kata.log"
        fail_flag = self.root / "fail_t2_meta"
        fake = bin_dir / "kata"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"log_path = pathlib.Path({str(log)!r})\n"
            f"fail_flag = pathlib.Path({str(fail_flag)!r})\n"
            "with log_path.open('a') as fh:\n"
            "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1] == 'create':\n"
            "    print(json.dumps({'issue': {'short_id': 'ab01'}}))\n"
            "elif sys.argv[1:3] == ['meta', 'set'] and sys.argv[3] == 'demo-frontend#ab01' and fail_flag.exists():\n"
            "    sys.stderr.write('simulated meta failure on T2\\n')\n"
            "    sys.exit(1)\n"
        )
        fake.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
        try:
            # Record T2 initially, while T0 is added later in v2 before T2 in dependency order
            code, _, err = run_main("record", str(intake_path), "--apply")
            self.assertEqual(code, 0, err)

            bundle_v2, _, receipt_v2 = self.write_bundle(
                name="bundle-v2",
                receipt_id="rcpt-222222222222222222222222",
                observed_at="2026-12-10T12:00:00Z",
                updated="2026-12-10T11:55:00Z",
                summary="Updated summary for v2",
            )
            code, _, err = run_main("refresh", str(intake_path), "--collector-bundle", str(bundle_v2))
            self.assertEqual(code, 0, err)
            ticket_dir = self.out / "DEMO-7"
            refresh_info = json.loads((ticket_dir / "refresh.json").read_text())
            new_source = json.loads((ticket_dir / "source.json").read_text())
            new_task = textwrap.dedent(
                """
                [[task]]
                id = "T0"
                project = "demo-db"
                title = "Add schema migration"
                outcome = "Database table stores retired state."
                acceptance = ["Migration runs cleanly."]
                approved_by = "owner"
                approved_at = "2026-12-10"
                """
            )
            updated_toml = (
                intake_path.read_text()
                .replace(refresh_info["previous_sha256"], new_source["provenance"]["sha256"])
                .replace(receipt_v1["receipt_id"], receipt_v2["receipt_id"])
                .replace("2026-12-09T10:00:00Z", "2026-12-10T11:55:00Z")
                .replace("[[task]]\nid = \"T1\"", new_task.strip() + "\n\n[[task]]\nid = \"T1\"")
            )
            intake_path.write_text(updated_toml)

            # Fail during T2 metadata update after T0 is newly created and T1 is updated
            fail_flag.write_text("1")
            code, _, err = run_main("record", str(intake_path), "--apply")
            self.assertEqual(code, 1)
            self.assertIn("simulated meta failure on T2", err)

            # Remove failure condition and retry: T0 and T1 must not be recreated, and T2 must be updated to v2
            fail_flag.unlink()
            log.write_text("")
            code, out, err = run_main("record", str(intake_path), "--apply")
            self.assertEqual(code, 0, err)
            self.assertIn("T2: updated metadata on demo-frontend#ab01", out)
            calls = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertFalse(any(c[0] == "create" for c in calls))
            meta_updates = {(c[2], c[3]): c[4] for c in calls if c[:2] == ["meta", "set"]}
            self.assertEqual(meta_updates[("demo-frontend#ab01", "collector.receipt_id")], receipt_v2["receipt_id"])
        finally:
            os.environ["PATH"] = old_path




if __name__ == "__main__":
    unittest.main()
