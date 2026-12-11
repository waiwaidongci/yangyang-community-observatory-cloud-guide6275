"""Regression tests for the Dongtai lecture-handout batch service.

The worked example in the task statement (four sessions, guides 甲乙丙丁 and
points 东西南北) is encoded exactly, together with the 24-session / two-guide
balance and 150 ms pickup budget, concurrent pickup/issuance semantics,
version snapshots, the replan Pareto frontier and the citation provenance
story (empty-word queries and the 公园边/山脊 archive swap).
"""
import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import lecture, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from tests.test_cycle import EvidenceCase

ROOT = Path(__file__).resolve().parents[1]

EXAMPLE_PEOPLE = ["甲", "乙", "丙", "丁"]
EXAMPLE_POINTS = ["东", "西", "南", "北"]
EXAMPLE_OLD_CAPS = {
    "甲": ["东", "西", "北"],
    "乙": ["东", "南"],
    "丙": ["东", "西"],
    "丁": ["东", "南", "北"],
}
EXAMPLE_NEW_CAPS = {
    "甲": ["东", "西", "南"],
    "乙": ["南", "北"],
    "丙": ["东", "西", "北"],
    "丁": ["南", "北"],
}
EXAMPLE_QUOTES = {"东": "东观测原话", "西": "西观测原话",
                  "南": "南观测原话", "北": "北观测原话"}


def example_batch(**overrides):
    data = {
        "batch": "example-four",
        "sessions": [1, 2, 3, 4],
        "people": EXAMPLE_PEOPLE,
        "points": EXAMPLE_POINTS,
        "capabilities": EXAMPLE_OLD_CAPS,
        "quotes": EXAMPLE_QUOTES,
    }
    data.update(overrides)
    return data


class LectureCase(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "lecture.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def call(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def dispatch(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)

    def expect_error(self, action, data, status, code):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        return caught.exception


class WorkedExampleTests(LectureCase):
    def test_canonical_enumeration_and_equal_balance(self):
        result = self.call("create-lecture-batch", example_batch())
        self.assertFalse(result["replayed"])
        self.assertEqual(result["arrangement_count"], 4)
        self.assertEqual(result["share"], 1)
        self.assertEqual(result["counts"], {"m0": 1, "m1": 1, "m2": 1, "m3": 1})
        self.assertEqual(result["allocation"], {"1": "m0", "2": "m1", "3": "m2", "4": "m3"})
        # Fixed guide order + catalog point order DFS yields this canonical order.
        self.assertEqual(
            [a["assignment"] for a in result["arrangements"]],
            [
                {"甲": "东", "乙": "南", "丙": "西", "丁": "北"},
                {"甲": "西", "乙": "南", "丙": "东", "丁": "北"},
                {"甲": "北", "乙": "东", "丙": "西", "丁": "南"},
                {"甲": "北", "乙": "南", "丙": "西", "丁": "东"},
            ],
        )
        script = self.call("read-lecture-session", {"batch": "example-four", "session": 1})
        self.assertEqual(script["version"], "v1")
        self.assertEqual({line["person"]: line["point"] for line in script["lines"]},
                         {"甲": "东", "乙": "南", "丙": "西", "丁": "北"})
        self.assertEqual([line["quotation"] for line in script["lines"]],
                         ["东观测原话", "南观测原话", "西观测原话", "北观测原话"])
        self.assertEqual(script["proof"], self.call(
            "read-lecture-session", {"batch": "example-four", "session": 1})["proof"])

    def test_replan_curve_matches_worked_example(self):
        self.call("create-lecture-batch", example_batch())
        self.call("revise-lecture-version", {
            "batch": "example-four", "version": "v2", "capabilities": EXAMPLE_NEW_CAPS})
        analysis = self.call("analyze-lecture-replan", {"batch": "example-four"})
        self.assertEqual((analysis["from_version"], analysis["to_version"]), ("v1", "v2"))
        curve = {item["max_changes"]: item for item in analysis["curve"]}
        self.assertEqual(len(curve), 5)
        self.assertFalse(curve[0]["feasible"])
        self.assertFalse(curve[1]["feasible"])
        self.assertTrue(curve[2]["feasible"])
        self.assertEqual((curve[2]["min_changed_sessions"],
                          curve[2]["max_changes_per_session"],
                          curve[2]["changed_sessions"]), (4, 2, [1, 2, 3, 4]))
        self.assertEqual((curve[3]["min_changed_sessions"],
                          curve[3]["max_changes_per_session"],
                          curve[3]["changed_sessions"]), (2, 3, [3, 4]))
        self.assertEqual(curve[4]["min_changed_sessions"], 2)
        # The exact k=3 assignment keeps the two overlapping arrangements and
        # swaps the remaining sessions with three guide changes each.
        by_session = {entry["session"]: entry for entry in curve[3]["sessions"]}
        self.assertEqual(by_session[1]["arrangement_id"], "m0")
        self.assertEqual(by_session[2]["arrangement_id"], "m2")
        self.assertEqual(by_session[3]["arrangement_id"], "m3")
        self.assertEqual(by_session[4]["arrangement_id"], "m1")
        self.assertEqual([c["person"] for c in by_session[3]["changes"]],
                         ["甲", "乙", "丙"])
        self.assertEqual([(c["from_point"], c["to_point"]) for c in by_session[3]["changes"]],
                         [("北", "西"), ("东", "北"), ("西", "东")])
        # Pareto frontier: (C=2,D=3) and (C=4,D=2).
        self.assertEqual(
            [(f["changed_session_count"], f["max_changes_per_session"], f["changed_sessions"])
             for f in analysis["frontier"]],
            [(2, 3, [3, 4]), (4, 2, [1, 2, 3, 4])],
        )
        # Single-k query is reflected as requested_curve and flattened top-level.
        single = self.call("analyze-lecture-replan",
                           {"batch": "example-four", "max_changes": 2})
        self.assertEqual(single["requested_curve"]["min_changed_sessions"], 4)
        self.assertEqual(single["min_changed_sessions"], 4)
        self.assertEqual(single["changed_sessions"], [1, 2, 3, 4])

    def test_inline_capabilities_analyzed_without_new_version(self):
        self.call("create-lecture-batch", example_batch())
        analysis = self.call("query-lecture-replan",
                             {"batch": "example-four", "capabilities": EXAMPLE_NEW_CAPS})
        self.assertEqual(analysis["to_version"], "draft")
        self.assertEqual(analysis["from_version"], "v1")
        self.assertEqual(
            [(f["changed_session_count"], f["max_changes_per_session"])
             for f in analysis["frontier"]],
            [(2, 3), (4, 2)])
        single = self.call("minimum-lecture-session-changes",
                           {"batch": "example-four", "capabilities": EXAMPLE_NEW_CAPS,
                            "max_changes": 3})
        self.assertEqual(single["min_changed_sessions"], 2)
        self.assertEqual(single["changed_sessions"], [3, 4])

    def test_dual_caps_conflict_service_choices_and_improvement_flags(self):
        self.call("create-lecture-batch", example_batch())
        self.call("revise-lecture-version", {
            "batch": "example-four", "version": "v2", "capabilities": EXAMPLE_NEW_CAPS})

        crew = self.call("optimize-lecture-replan", {
            "batch": "example-four",
            "max_changed_sessions": 3,
            "max_changes_per_session": 2,
            "priority": "crew",
        })
        self.assertFalse(crew["caps_satisfied"])
        self.assertEqual(crew["resolution"], "protect_changed_sessions")
        self.assertEqual((crew["changed_session_count"], crew["max_changes_per_session"]), (2, 3))
        self.assertEqual(crew["changed_sessions"], [3, 4])
        self.assertFalse(crew["improvements"]["reduce_changed_sessions_possible"])
        self.assertFalse(crew["improvements"]["reduce_max_changes_possible"])
        self.assertTrue(crew["plan_id"])

        teachers = self.call("optimize-lecture-replan", {
            "batch": "example-four",
            "max_changed_sessions": 3,
            "max_changes_per_session": 2,
            "priority": "teachers",
        })
        self.assertEqual(teachers["resolution"], "protect_max_changes")
        self.assertEqual((teachers["changed_session_count"],
                          teachers["max_changes_per_session"]), (4, 2))
        self.assertEqual(teachers["changed_sessions"], [1, 2, 3, 4])

        met = self.call("optimize-lecture-replan", {
            "batch": "example-four",
            "max_changed_sessions": 2,
            "max_changes_per_session": 3,
        })
        self.assertTrue(met["caps_satisfied"])
        self.assertEqual(met["resolution"], "both_caps_met")
        self.assertEqual((met["changed_session_count"], met["max_changes_per_session"]), (2, 3))

        tight = self.call("optimize-lecture-replan", {
            "batch": "example-four",
            "max_changed_sessions": 4,
            "max_changes_per_session": 2,
        })
        self.assertTrue(tight["caps_satisfied"])
        self.assertEqual(tight["changed_session_count"], 4)

    def test_improvement_report_detects_remaining_room(self):
        chosen = {"changed_session_count": 3, "max_changes_per_session": 4,
                  "changed_sessions": [1, 2, 3]}
        frontier = [
            {"changed_session_count": 2, "max_changes_per_session": 3,
             "changed_sessions": [3, 4]},
            {"changed_session_count": 4, "max_changes_per_session": 2,
             "changed_sessions": [1, 2, 3, 4]},
        ]
        report = lecture.improvement_report(chosen, frontier)
        self.assertTrue(report["reduce_changed_sessions_possible"])
        self.assertTrue(report["reduce_max_changes_possible"])
        self.assertEqual(len(report["alternatives"]), 2)

    def test_apply_plan_makes_session_reads_follow_new_draft(self):
        self.call("create-lecture-batch", example_batch())
        self.call("revise-lecture-version", {
            "batch": "example-four", "version": "v2", "capabilities": EXAMPLE_NEW_CAPS})
        plan = self.call("optimize-lecture-replan", {
            "batch": "example-four",
            "max_changed_sessions": 3, "max_changes_per_session": 2,
            "priority": "teachers",
        })
        # Teachers' pick is the (C=4,D=2) plan whose session 1 moves to v2 m2.
        self.call("apply-lecture-replan", {"batch": "example-four", "plan": plan["plan_id"]})
        current = self.call("read-lecture-session",
                            {"batch": "example-four", "session": 1})
        self.assertEqual(current["version"], "v2")
        self.assertEqual(current["arrangement_id"], "m2")
        self.assertEqual({line["person"]: line["point"] for line in current["lines"]},
                         {"甲": "西", "乙": "南", "丙": "东", "丁": "北"})
        issued = self.call("issue-lecture-script",
                           {"batch": "example-four", "session": 2, "recipient": "王老师"})
        self.assertEqual(issued["plan_id"], plan["plan_id"])
        self.assertEqual(issued["arrangement_id"], "m3")


class BalanceGateTests(LectureCase):
    def test_no_feasible_arrangement_is_reported_before_issue(self):
        data = example_batch(
            batch="empty-graph", sessions=[1, 2],
            people=["甲", "乙"], points=["东", "西"],
            capabilities={"甲": ["东"], "乙": []})
        preview = self.call("preview-lecture-batch", data)
        self.assertFalse(preview["feasible"])
        self.assertEqual(preview["reason"]["code"], "no_feasible_arrangement")
        self.assertIn("乙", preview["reason"]["details"]["empty_capability_people"])
        self.expect_error("create-lecture-batch", data, 422, "lecture_no_arrangement")

    def test_indivisible_session_count_is_rejected_with_reason(self):
        data = example_batch(
            batch="odd-sessions", sessions=[1, 2, 3, 4, 5],
            people=["甲", "乙"], points=["东", "西"],
            capabilities={"甲": ["东", "西"], "乙": ["东", "西"]})
        preview = self.call("preview-lecture-batch", data)
        self.assertFalse(preview["feasible"])
        self.assertEqual(preview["reason"]["code"], "balance_indivisible")
        self.assertEqual(preview["reason"]["details"]["remainder"], 1)
        self.expect_error("create-lecture-batch", data, 422,
                          "lecture_balance_indivisible")

    def test_people_and_points_must_match(self):
        data = example_batch(batch="mismatch", people=["甲", "乙"], points=["东"])
        self.expect_error("create-lecture-batch", data, 422, "invalid_action_input")

    def test_batch_resubmission_replays_and_conflicts(self):
        data = example_batch()
        first = self.call("create-lecture-batch", data)
        second = self.call("create-lecture-batch", data)
        self.assertFalse(first["replayed"])
        self.assertTrue(second["replayed"])
        conflict = example_batch(capabilities={**EXAMPLE_OLD_CAPS, "甲": ["东"]})
        self.expect_error("create-lecture-batch", conflict, 409, "batch_conflict")


class IssuanceAndSnapshotTests(LectureCase):
    def setUp(self):
        super().setUp()
        self.call("create-lecture-batch", example_batch())

    def test_original_order_retry_never_duplicates_issue(self):
        body = {"batch": "example-four", "session": 1, "order": "slip-001"}
        first = self.call("issue-lecture-script", body)
        second, replayed = self.dispatch("issue-lecture-script", body)
        self.assertFalse(replayed)  # no transport idempotency key
        self.assertTrue(second["replayed"])  # action-level original-order replay
        self.assertEqual(first["issue_no"], second["issue_no"])
        with self.app.storage.connection() as db:
            count = db.execute("SELECT COUNT(*) FROM lecture_issues WHERE order_id=?",
                               ("slip-001",)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_explicit_issue_number_and_readback(self):
        issued = self.call("issue-lecture-script", {
            "batch": "example-four", "session": 2, "issue": "ISSUE-EXAMPLE-2"})
        self.assertEqual(issued["issue_no"], "ISSUE-EXAMPLE-2")
        retry = self.call("issue-lecture-script", {
            "batch": "example-four", "session": 2, "issue": "ISSUE-EXAMPLE-2"})
        self.assertTrue(retry["replayed"])
        self.expect_error("issue-lecture-script", {
            "batch": "example-four", "session": 3, "issue": "ISSUE-EXAMPLE-2"},
            409, "issue_conflict")
        back = self.call("read-lecture-issue", {"issue": "ISSUE-EXAMPLE-2"})
        self.assertEqual(back["batch"], "example-four")
        self.assertEqual(back["version"], "v1")
        self.assertEqual(back["session"], 2)
        self.assertEqual({line["person"]: line["point"] for line in back["lines"]},
                         {"甲": "西", "乙": "南", "丙": "东", "丁": "北"})
        self.assertEqual(back["lines"][0]["quotation"], "西观测原话")
        self.expect_error("read-lecture-issue", {"issue": "NOPE"}, 404,
                          "lecture_issue_unknown")

    def test_issued_snapshot_survives_new_version(self):
        old = self.call("issue-lecture-script",
                         {"batch": "example-four", "session": 3, "order": "old-slip"})
        self.assertEqual(old["version"], "v1")
        self.assertEqual(old["arrangement_id"], "m2")
        # New version changes capabilities and one point's citation wording.
        self.call("revise-lecture-version", {
            "batch": "example-four", "version": "v2",
            "capabilities": EXAMPLE_NEW_CAPS,
            "quotes": {"东": "东-复核后原话"}})
        snapshot = self.call("read-lecture-issue", {"issue": old["issue_no"]})
        self.assertEqual(snapshot["version"], "v1")
        self.assertEqual(snapshot["arrangement_id"], "m2")
        self.assertEqual({l["person"]: l["point"] for l in snapshot["lines"]},
                         {"甲": "北", "乙": "东", "丙": "西", "丁": "南"})
        east_snapshot = next(l for l in snapshot["lines"] if l["point"] == "东")
        self.assertEqual(east_snapshot["quotation"], "东观测原话")
        current = self.call("read-lecture-session",
                            {"batch": "example-four", "session": 3})
        self.assertEqual(current["version"], "v2")
        self.assertEqual(current["arrangement_id"], "m2")
        self.assertEqual({l["person"]: l["point"] for l in current["lines"]},
                         {"甲": "西", "乙": "南", "丙": "东", "丁": "北"})
        east_line = next(l for l in current["lines"] if l["point"] == "东")
        self.assertEqual(east_line["quotation"], "东-复核后原话")

    def test_concurrent_same_order_produces_single_issuance(self):
        body = {"batch": "example-four", "session": 4, "order": "hot-order"}
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(
                lambda _: self.app.dispatch("issue-lecture-script", body), range(10)))
        issue_numbers = {result["issue_no"] for result, _replayed in results}
        self.assertEqual(len(issue_numbers), 1)
        action_replays = [result.get("replayed") for result, _replayed in results]
        self.assertEqual(sum(1 for flag in action_replays if not flag), 1)
        with self.app.storage.connection() as db:
            count = db.execute("SELECT COUNT(*) FROM lecture_issues WHERE order_id=?",
                               ("hot-order",)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_concurrent_pickups_of_same_session_are_whole_one_version_scripts(self):
        def pickup(_):
            return self.call("issue-lecture-script",
                             {"batch": "example-four", "session": 2,
                              "recipient": f"teacher-{_}"})
        with ThreadPoolExecutor(max_workers=8) as pool:
            scripts = list(pool.map(pickup, range(8)))
        self.assertEqual(len({s["issue_no"] for s in scripts}), 8)
        for script in scripts:
            self.assertEqual(script["version"], "v1")
            self.assertEqual(script["arrangement_id"], "m1")
            self.assertEqual(len(script["lines"]), 4)
            self.assertTrue(all(line["quotation"] for line in script["lines"]))
            self.assertEqual(script["read_kind"], "issued_snapshot")

    def test_framework_idempotency_key_replays_issue(self):
        body = {"batch": "example-four", "session": 1}
        first, replayed_first = self.dispatch("issue-lecture-script", body, "key-issue-1")
        second, replayed_second = self.dispatch("issue-lecture-script", body, "key-issue-1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first["issue_no"], second["issue_no"])
        conflict_body = {"batch": "example-four", "session": 2}
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("issue-lecture-script", conflict_body, "key-issue-1")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "request_conflict")


class TwentyFourSessionPerformanceTests(LectureCase):
    def _batch(self):
        return example_batch(
            batch="dongtai-24", sessions=list(range(1, 25)),
            people=["讲解员甲", "讲解员乙"],
            points=["公园边", "山脊"],
            capabilities={"讲解员甲": ["公园边", "山脊"],
                          "讲解员乙": ["公园边", "山脊"]},
            quotes={"公园边": "公园边云量 42%，能见度 4.6 公里。",
                    "山脊": "山脊云量 48%，能见度 4.2 公里。"})

    def test_two_arrangements_split_twelve_and_pickup_under_150ms(self):
        result = self.call("create-lecture-batch", self._batch())
        self.assertEqual(result["arrangement_count"], 2)
        self.assertEqual(result["counts"], {"m0": 12, "m1": 12})
        odd = even = 0
        read_times, issue_times = [], []
        for session in range(1, 25):
            start = time.perf_counter()
            script = self.call("read-lecture-session",
                               {"batch": "dongtai-24", "session": session})
            read_times.append((time.perf_counter() - start) * 1000)
            expected_arr = "m0" if session % 2 == 1 else "m1"
            self.assertEqual(script["arrangement_id"], expected_arr)
            points = [line["point"] for line in script["lines"]]
            if expected_arr == "m0":
                self.assertEqual(points, ["公园边", "山脊"])
                odd += 1
            else:
                self.assertEqual(points, ["山脊", "公园边"])
                even += 1
            self.assertTrue(all(line["quotation"] for line in script["lines"]))
        self.assertEqual((odd, even), (12, 12))
        for session in range(1, 25):
            start = time.perf_counter()
            self.call("issue-lecture-script",
                      {"batch": "dongtai-24", "session": session})
            issue_times.append((time.perf_counter() - start) * 1000)
        self.assertLess(max(read_times), 150.0, f"read max {max(read_times):.2f}ms")
        self.assertLess(max(issue_times), 150.0, f"issue max {max(issue_times):.2f}ms")


class EngineApiTests(unittest.TestCase):
    def test_pure_engine_and_alias_modules(self):
        tuples = lecture.enumerate_arrangements(
            EXAMPLE_PEOPLE, EXAMPLE_POINTS, EXAMPLE_OLD_CAPS)
        self.assertEqual(len(tuples), 4)
        from service.domain import lectures as lectures_alias
        self.assertTrue(callable(lectures_alias.create_batch))
        self.assertTrue(callable(lectures_alias.optimize_replan))
        mapping, metrics = lecture.solve_capped_assignment(
            [tuple(t) for t in [
                ("东", "南", "西", "北"),
                ("西", "南", "东", "北"),
                ("北", "东", "西", "南"),
                ("北", "南", "西", "东")]],
            [{"tuple": t} for t in [
                ("东", "南", "西", "北"),
                ("东", "北", "西", "南"),
                ("西", "南", "东", "北"),
                ("西", "北", "东", "南")]],
            max_changes=3, quotas=[1, 1, 1, 1])
        self.assertTrue(metrics["feasible"])
        self.assertEqual(metrics["changed_session_count"], 2)


class HttpAndCliTests(LectureCase):
    def test_http_actions_and_idempotent_pickup(self):
        api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(api.server_close)
        worker = threading.Thread(target=api.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(api.shutdown)
        conn = HTTPConnection(*api.server_address, timeout=5)
        self.addCleanup(conn.close)

        def post(path, body, headers=None):
            conn.request("POST", path, json.dumps(body).encode("utf-8"),
                         {"Content-Type": "application/json", **(headers or {})})
            response = conn.getresponse()
            return response.status, json.loads(response.read())

        status, body = post("/v1/actions/create-lecture-batch", example_batch())
        self.assertEqual(status, 200, body)
        self.assertTrue(body["result"]["feasible"])
        status, body = post("/v1/actions/issue-lecture-script",
                            {"batch": "example-four", "session": 1},
                            {"Idempotency-Key": "http-pickup-1"})
        self.assertEqual(status, 200, body)
        issue_no = body["result"]["issue_no"]
        self.assertFalse(body["replayed"])
        status, replay = post("/v1/actions/issue-lecture-script",
                               {"batch": "example-four", "session": 1},
                               {"Idempotency-Key": "http-pickup-1"})
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"]["issue_no"], issue_no)
        status, body = post("/v1/actions/read-lecture-issue", {"issue": issue_no})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["session"], 1)

    def test_cli_subcommand_runs_lecture_action(self):
        payload = json.dumps(example_batch(batch="cli-batch"))
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(self.db),
             "create-lecture-batch", "--json", payload],
            cwd=str(ROOT), check=False, capture_output=True, text=True, timeout=30)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        parsed = json.loads(completed.stdout)
        self.assertEqual(parsed["result"]["batch"], "cli-batch")
        self.assertEqual(parsed["replayed"], False)


class CitationProvenanceStoryTests(EvidenceCase):
    """The opening 24-query / archive-swap story against the real citation service."""

    def _empty_request(self):
        request = json.loads(json.dumps(self.sample["request"]))
        request["query"]["words"] = ""
        return request

    def _first_observation_doc(self, answer):
        observation_heads = [
            citation for citation in answer["citations"]
            if str(citation.get("heading", "")).startswith(("公园边", "山脊"))]
        return observation_heads[0]["document"], observation_heads[0]["heading"]

    def test_twenty_four_empty_queries_and_archive_swap_pin_quotes(self):
        self.seed()
        request = self._empty_request()

        first_docs = []
        for _ in range(24):
            answer = self.call("find-observatory-deck-guide", request)
            self.assertTrue(answer["decision"]["issuable"], answer["decision"])
            doc, heading = self._first_observation_doc(answer)
            first_docs.append((doc, heading))
        self.assertTrue(all(doc == "bulletin-2" and heading.startswith("公园边")
                            for doc, heading in first_docs), first_docs[:3])

        # Compile a batch on the live issuable open answer; the lecture layer
        # pins point -> archive + exact original text at creation time.
        batch = self.call("create-lecture-batch", {
            "batch": "dongtai-citation",
            "session_count": 4,
            "people": ["guide-a", "guide-b"],
            "points": ["park-edge", "ridge"],
            "capabilities": {"guide-a": ["park-edge", "ridge"],
                             "guide-b": ["park-edge", "ridge"]},
            "citation_source": request,
        })
        self.assertTrue(batch["feasible"])
        script = self.call("read-lecture-session",
                           {"batch": "dongtai-citation", "session": 1})
        park = next(line for line in script["lines"] if line["point"] == "park-edge")
        ridge = next(line for line in script["lines"] if line["point"] == "ridge")
        self.assertEqual(park["archive"], "bulletin-2")
        self.assertEqual(park["quotation"], "公园边云量 42%，能见度 4.6 公里。")
        self.assertEqual(ridge["archive"], "bulletin-3")
        self.assertEqual(ridge["quotation"], "山脊云量 48%，能见度 4.2 公里。")
        issued = self.call("issue-lecture-script",
                           {"batch": "dongtai-citation", "session": 1, "order": "cite-slip"})

        # Swap the two observations' archive numbers in a new published edition.
        park_record = self.sample["initial"]["rows"][1]["record"]
        ridge_record = self.sample["initial"]["rows"][2]["record"]
        swap_rows = [
            {"operation": "upsert", "scope": "published", "starts": 10, "until": 100,
             "document": "bulletin-2", "record": ridge_record},
            {"operation": "upsert", "scope": "published", "starts": 10, "until": 100,
             "document": "bulletin-3", "record": park_record},
        ]
        self.patch("archive-swap-edition", swap_rows)

        answer = self.call("find-observatory-deck-guide", request)
        doc, heading = self._first_observation_doc(answer)
        self.assertEqual(doc, "bulletin-2")
        self.assertTrue(heading.startswith("山脊"), heading)

        # The handed-out copy keeps the exact quote/archive captured at pickup.
        snapshot = self.call("read-lecture-issue", {"issue": issued["issue_no"]})
        park_snap = next(line for line in snapshot["lines"] if line["point"] == "park-edge")
        self.assertEqual(park_snap["archive"], "bulletin-2")
        self.assertEqual(park_snap["quotation"], "公园边云量 42%，能见度 4.6 公里。")

    def test_batch_can_be_compiled_from_a_raw_citation_answer(self):
        self.seed()
        answer = self.call("find-observatory-deck-guide", self.sample["request"])
        self.assertTrue(answer["decision"]["issuable"])
        batch = self.call("create-lecture-batch", {
            "batch": "dongtai-answer",
            "sessions": [1, 2],
            "people": ["guide-a", "guide-b"],
            "points": ["park-edge", "ridge"],
            "capabilities": {"guide-a": ["park-edge", "ridge"],
                             "guide-b": ["park-edge", "ridge"]},
            "answer": answer,
        })
        self.assertTrue(batch["feasible"])
        script = self.call("read-lecture-session",
                           {"batch": "dongtai-answer", "session": 1})
        by_point = {line["point"]: line for line in script["lines"]}
        self.assertEqual(by_point["park-edge"]["archive"], "bulletin-2")
        self.assertEqual(by_point["park-edge"]["quotation"],
                         "公园边云量 42%，能见度 4.6 公里。")
        self.assertEqual(by_point["ridge"]["archive"], "bulletin-3")
        self.assertEqual(by_point["ridge"]["quotation"],
                         "山脊云量 48%，能见度 4.2 公里。")


if __name__ == "__main__":
    unittest.main()
