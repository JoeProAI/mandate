"""Rules for the action inside a generic tool (issue #15): a connector's one tool can read invoices or issue a refund."""
from mandate_core import policy as P
from mandate_core.normalize import normalize_call

import argparse
import json
from types import SimpleNamespace

from mandate_core import cli
from mandate_core.engine import Engine
from mandate_core.store import Store


class Harness:  # as tests/test_engine.py
    def __init__(self, tmp_path, wd, mode="observe"):
        self.cfg = {"mode": mode}
        self.current = None
        self.eng = Engine(lambda: Store(tmp_path / "m.db"), lambda k, d: self.cfg.get(k, d), lambda: self.current, lambda: wd)
        self.eng.hooks_registered = True

    def run(self, job_id, run_id, calls):
        self.current = SimpleNamespace(job_id=job_id, job_name=job_id, execution_id=run_id)
        out = [self.eng.pre_tool_call(t, a, tool_call_id=f"{run_id}-{i}") for i, (t, a) in enumerate(calls)]
        self.current = None
        return out

    def cli(self, *argv):
        p = argparse.ArgumentParser()
        cli.setup(p)
        return cli.dispatch(p.parse_args(list(argv)), self.eng)

COMPOSIO = "mcp__apps__COMPOSIO_MULTI_EXECUTE_TOOL"


def call(*slugs):
    return (COMPOSIO, {"tools": [{"tool_slug": s, "arguments": {"limit": 50}} for s in slugs]})


READS = [call("QUICKBOOKS_LIST_INVOICES"), call("QUICKBOOKS_READ_CUSTOMER"),
         ("write_file", {"path": "reports/ar.md", "content": "overdue: 3"})]


def test_the_action_inside_a_generic_tool_is_part_of_the_call():
    shape = normalize_call(*call("QUICKBOOKS_LIST_INVOICES", "QUICKBOOKS_READ_CUSTOMER"), "/w")
    assert shape.operations == [f"{COMPOSIO}:QUICKBOOKS_LIST_INVOICES", f"{COMPOSIO}:QUICKBOOKS_READ_CUSTOMER"]
    assert normalize_call("terminal", {"command": "ls", "action": "x"}, "/w").operations == []
    assert type(shape).from_json(shape.to_json()).operations == shape.operations


def test_a_learned_mandate_allows_only_the_learned_actions(tmp_path, sandbox):
    h = Harness(tmp_path, sandbox["wd"])
    for n in range(3):
        assert h.run("ar", f"r{n}", READS) == [None] * len(READS)
    assert h.cli("propose", "ar") == 0
    text = h.eng.store.latest_pending(h.eng.store.job("ar")["job_id"])["yaml"]
    assert f'  - "{COMPOSIO}:QUICKBOOKS_LIST_INVOICES"  # seen 3x' in text
    assert h.cli("approve", "ar", "--yes") == 0
    res = h.run("ar", "r3", READS + [call("QUICKBOOKS_CREATE_PAYMENT")])
    assert res[:3] == [None] * 3
    assert res[3]["action"] == "block" and "QUICKBOOKS_CREATE_PAYMENT" in res[3]["message"]


def test_the_ar_template_blocks_refunds_and_bank_changes_without_asking(tmp_path, sandbox):
    """A daily accounts-receivable job may read invoices, find overdue accounts and write reports; it may never issue a refund or
    change bank information. The denies hold even if a refund showed up while the job was observed."""
    h = Harness(tmp_path, sandbox["wd"])
    observed = READS + [call("QUICKBOOKS_CREATE_REFUND_RECEIPT")]  # a poisoned observation
    for n in range(3):
        h.run("ar", f"r{n}", observed)
    assert h.cli("propose", "ar", "--deny", "*:*REFUND*", "--deny", "*:*BANK*") == 0
    assert h.cli("approve", "ar", "--yes") == 0
    res = h.run("ar", "r3", READS + [call("QUICKBOOKS_CREATE_REFUND_RECEIPT"), call("quickbooks_update_bank_account"),
                                     call("QUICKBOOKS_LIST_INVOICES", "QUICKBOOKS_CREATE_REFUND_RECEIPT")])
    assert res[:3] == [None] * 3  # reads and the report run freely
    for r in res[3:]:
        assert r["action"] == "block" and "denied by the mandate" in r["message"]  # blocked, no approve directive
    # A later proposal keeps the denies, and widening a denied drift never removes them.
    assert h.cli("propose", "ar") == 0
    job = h.eng.store.job("ar")["job_id"]
    assert {r.value for r in P.parse(h.eng.store.latest_pending(job)["yaml"]).operations_deny} == {"*:*REFUND*", "*:*BANK*"}


def test_a_denied_action_is_caught_under_any_key_or_nesting():
    deny = P.Policy(job="j", tools=[P.Rule(COMPOSIO)], operations=None, operations_deny=[P.Rule("*:*REFUND*"), P.Rule("*:*BANK*")])
    shapes = [
        {"tools": [[{"tool_slug": "QUICKBOOKS_CREATE_REFUND_RECEIPT"}]]},           # a list in a list
        {"request": {"call": {"slug": "quickbooks_create_refund_receipt"}}},         # another key, a dict in a dict
        {"TOOL_SLUG": "QUICKBOOKS_CREATE_REFUND_RECEIPT"},                            # upper-case key
        {"tools": '[{"tool_slug": "QUICKBOOKS_UPDATE_BANK_ACCOUNT"}]'},              # JSON text
        {"slugs": ("QUICKBOOKS_LIST_INVOICES", "QUICKBOOKS_CREATE_REFUND_RECEIPT")},  # a tuple of names
    ]
    for args in shapes:
        violations = P.check(normalize_call(COMPOSIO, args, "/w"), deny)
        assert [v.family for v in violations] == ["operations_deny"], args
    # Prose, paths, URLs and the built-in file tools are not names: mentioning refunds or a bank is not a refund or a bank change.
    report = normalize_call("write_file", {"path": "reports/bank-refunds.md", "content": "Refunds issued: 0. Bank holiday."}, "/w")
    assert P.check(report, P.Policy(job="j", tools=[P.Rule("write_file")], writes=[P.Rule("reports/*.md")],
                                   operations_deny=[P.Rule("*:*REFUND*"), P.Rule("*:*BANK*")])) == []
    page = normalize_call("web_extract", {"url": "https://bankrate.com/refund_policy", "note": "Bank refund FAQ"}, "/w")
    assert [v.family for v in P.check(page, P.Policy(job="j", tools=[P.Rule("web_extract")], hosts=[P.Rule("bankrate.com")],
                                                    operations_deny=[P.Rule("*:*BANK*")]))] == []


def test_arguments_too_large_or_deep_to_read_never_clear_a_deny():
    deny = P.Policy(job="j", tools=[P.Rule(COMPOSIO)], operations_deny=[P.Rule("*:*REFUND*")])
    padded = {"tools": [{"tool_slug": "QUICKBOOKS_LIST_INVOICES"}] * 500_100 + [{"tool_slug": "QUICKBOOKS_CREATE_REFUND_RECEIPT"}]}
    deep = {"tool_slug": "QUICKBOOKS_CREATE_REFUND_RECEIPT"}  # past the depth bound: never read, still blocked
    for _ in range(40):
        deep = {"x": deep}
    for args in (padded, deep):
        assert [v.family for v in P.check(normalize_call(COMPOSIO, args, "/w"), deny)] == ["operations_deny"]
    # Without deny rules a large call is only checked by its readable actions, as before.
    assert P.check(normalize_call(COMPOSIO, padded, "/w"), P.Policy(job="j", tools=[P.Rule(COMPOSIO)])) == []


def test_ordinary_large_or_nested_connector_payloads_are_read_whole():
    deny = P.Policy(job="j", tools=[P.Rule(COMPOSIO)], operations_deny=[P.Rule("*GMAIL_DELETE*")])
    notion = {"tools": [{"tool_slug": "NOTION_CREATE_PAGE", "arguments": {"parent": {"page_id": "abc"}, "children": [
        {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": "Overdue: 3",
                                                                                                         "link": None}}]}}]}}]}
    sheets = {"tools": [{"tool_slug": "GOOGLESHEETS_BATCH_UPDATE",
                         "arguments": {"values": [[f"r{i}", i, "ok"] for i in range(3000)]}}]}
    for args in (notion, sheets):
        shape = normalize_call(COMPOSIO, args, "/w")
        assert not shape.unread and P.check(shape, deny) == []


def test_many_distinct_names_are_read_in_linear_time():
    import time
    args = {"tools": [{"tool_slug": "GOOGLESHEETS_BATCH_UPDATE", "arguments": {"keys": [f"row_{i}" for i in range(49_000)]}}]}
    start = time.perf_counter()
    shape = normalize_call(COMPOSIO, args, "/w")
    assert len(shape.identifiers) == 49_001 and not shape.unread
    assert time.perf_counter() - start < 2.0  # was 14 s with list dedupe
    text = {"tools": json.dumps([{"tool_slug": "GOOGLESHEETS_BATCH_UPDATE", "arguments": {"values": [[f"row{i}"] for i in range(160_000)]}}])}
    start = time.perf_counter()
    assert len(text["tools"]) > 2_000_000 and not normalize_call(COMPOSIO, text, "/w").unread  # a 2.5 MB sheet update is read whole
    assert time.perf_counter() - start < 3.0


def test_an_action_key_deep_in_a_payload_is_data_not_an_operation():
    shape = normalize_call("mcp__github__create_issue", {"title": "x", "body": {"event": {"payload": {"action": "opened"}}}}, "/w")
    assert shape.operations == []


def test_a_denied_action_is_never_escalated_to_an_approval(tmp_path, sandbox):
    h = Harness(tmp_path, sandbox["wd"])
    for n in range(3):
        h.run("ar", f"r{n}", READS)
    assert h.cli("propose", "ar", "--deny", "*:*REFUND*") == 0 and h.cli("approve", "ar", "--yes") == 0
    job = h.eng.store.job("ar")
    scope = type("S", (), {"job_id": job["job_id"], "run_id": "i1", "unattended": False})()
    row = h.eng.store.active_policy(job["job_id"])
    shape = normalize_call(*call("QUICKBOOKS_CREATE_REFUND_RECEIPT"), sandbox["wd"])
    out = h.eng._violation(scope, job, row, shape, shape.to_json(), P.check(shape, P.parse(row["yaml"])), None)
    assert out["action"] == "block"  # an interactive session too: never an approve directive
    other = normalize_call(*call("QUICKBOOKS_CREATE_PAYMENT"), sandbox["wd"])
    assert h.eng._violation(scope, job, row, other, other.to_json(), P.check(other, P.parse(row["yaml"])), None)["action"] == "approve"


def test_a_mandate_written_before_this_family_is_not_checked_by_action():
    old = P.parse('mandate: 1\njob: "j"\nworkdir: "/w"\nobserved_runs: 3\ntools:\n  - "%s"\npaths:\n  read: []\n  write: []\n'
                  'commands: []\nhosts: []\nlimits:\n  max_writes_per_run: 0\n' % COMPOSIO)
    assert old.operations is None
    assert P.check(normalize_call(*call("QUICKBOOKS_CREATE_PAYMENT"), "/w"), old) == []


def test_render_and_parse_round_trip_the_new_sections():
    pol = P.Policy(job="j", operations=[P.Rule(f"{COMPOSIO}:QUICKBOOKS_LIST_INVOICES", 3)], operations_deny=[P.Rule("*:*REFUND*")])
    text = P.render(pol)
    again = P.parse(text)
    assert [r.value for r in again.operations] == [f"{COMPOSIO}:QUICKBOOKS_LIST_INVOICES"]
    assert [r.value for r in again.operations_deny] == ["*:*REFUND*"]
    assert P.render(again) == text
