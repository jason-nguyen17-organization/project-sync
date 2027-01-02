"""Offline tests: a fake GitHub holds the board, so no network or token is used."""
import contextlib
import importlib.util
import io
import os
import pathlib
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ["PROJECTS"] = "2"
SCRIPT = pathlib.Path(__file__).parents[1] / "scripts" / "sync-status.py"
spec = importlib.util.spec_from_file_location("sync_status", SCRIPT)
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

COLUMNS = ["Backlog", "To Do", "In Progress", "Testing", "Chờ bạn", "Done", "Deployed"]
STATUSES = ["Draft", "Backlog", "Todo", "In progress", "In review", "Done",
            "Not planned", "Duplicate"]
LAST_WEEK = {"id": "s1", "title": "Sprint 1", "startDate": "2026-12-28", "duration": 7}
THIS_WEEK = {"id": "s2", "title": "Sprint 2", "startDate": "2027-01-04", "duration": 7}


class FakeGitHub:
    """Answers the script's queries from memory and applies its mutations."""

    def __init__(self, columns=COLUMNS, sprints=(LAST_WEEK, THIS_WEEK)):
        self.columns, self.sprints = list(columns), list(sprints)
        self.cards, self.new_issues, self.writes = {}, [], []

    def card(self, column, status="Backlog", closed=False, sprint=None):
        key = f"card{len(self.cards)}"
        self.cards[key] = {"column": column, "status": status, "closed": closed, "sprint": sprint}
        return self.cards[key]

    def issue(self, state="OPEN", on_board=False, age=90):
        created = datetime.now(timezone.utc) - timedelta(seconds=age)
        self.new_issues.append({
            "id": f"new{len(self.new_issues)}", "createdAt": sync.iso(created), "state": state,
            "projectItems": {"nodes": [{"project": {"id": "P"}}] if on_board else []}})

    def __call__(self, query, **v):
        if query.lstrip().startswith("mutation"):
            self.writes.append(query)
            return self.mutate(query, v)
        status_field = {"id": "F", "options": [{"id": c, "name": c} for c in self.columns]}
        fields = {"nodes": [{}, {"id": "S", "name": "Sprint", "configuration": {
            "duration": 7, "iterations": self.sprints, "completedIterations": []}}]}
        if query == sync.CHECK_QUERY:
            project = {"field": status_field, "sprint": fields["nodes"][1],
                       "items": {"totalCount": len(self.cards)},
                       "repositories": {"totalCount": 1, "nodes": [{"issues": {"totalCount": 0}}]}}
        elif query == sync.LINKED_QUERY:
            project = {"id": "P", "number": 2, "closed": False, "field": status_field,
                       "repositories": {"nodes": [{"nameWithOwner": "org/secret-repo"}]}}
        elif query == sync.SPRINT_PROJECT_QUERY:
            project = {"id": "P", "number": 2, "closed": False, "fields": fields}
        elif query == sync.ITEMS_QUERY:
            project = {"id": "P", "field": status_field, "fields": fields, "items": self.items()}
        elif query == sync.SPRINT_ITEMS_QUERY:
            return {"node": {"items": self.items()}}
        elif query == sync.NEW_CONTENT_QUERY:
            return {"repository": {"issues": {"nodes": list(self.new_issues)},
                                   "pullRequests": {"nodes": []}}}
        else:
            raise AssertionError("unexpected query")
        return {"organization": {"projectV2": project}}

    def items(self):
        statuses = {"nodes": [{"id": s, "name": s} for s in STATUSES]}
        return {"pageInfo": {"hasNextPage": False}, "nodes": [{
            "id": key, "isArchived": False, "updatedAt": "2027-01-04T00:00:00Z",
            "content": {"id": key, "state": "CLOSED" if c["closed"] else "OPEN",
                        "status": c["status"] and {"name": c["status"]},
                        "repository": {"planningStatuses": statuses}},
            "status": c["column"] and {"name": c["column"]},
            "sprint": c["sprint"] and {"iterationId": c["sprint"]},
        } for key, c in self.cards.items()]}

    def mutate(self, query, v):
        if query == sync.SET_BOARD:
            self.cards[v["item"]]["column"] = v["option"]
        elif query == sync.SET_ISSUE:
            self.cards[v["issue"]].update(
                status=v["status"], closed=v["status"] in ("Done", "Not planned", "Duplicate"))
        elif query == sync.SET_ITEM_SPRINT:
            self.cards[v["item"]]["sprint"] = v["iteration"]
        elif query == sync.CLEAR_ITEM_FIELD:
            self.cards[v["item"]]["sprint"] = None
        elif query == sync.SET_SPRINTS:
            self.sprints = [{"id": f"s{n}", **s} for n, s in enumerate(v["iterations"], 1)]
            return {"updateProjectV2Field": {"projectV2Field": {
                "configuration": {"iterations": self.sprints}}}}
        elif query == sync.ADD_ITEM:
            self.cards[v["content"]] = {"column": None, "status": None, "closed": False, "sprint": None}
            return {"addProjectV2ItemById": {"item": {"id": v["content"], "fieldValueByName": None}}}
        else:
            raise AssertionError("unexpected mutation")
        return {}


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.snapshot = {}
        self.set(DRY_RUN=False, TODAY="2027-01-05", WRITE_DELAY=0)

    def set(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(sync, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, function, *args):
        self.set(graphql=self.github)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            function(*args)
        return out.getvalue()

    def sync(self):
        return self.call(sync.sync_pass, self.snapshot)

    def run_main(self):
        self.set(load_json=lambda path: {}, save_json=lambda path, data: None)
        return self.call(sync.main)

    def test_first_sight_copies_every_column(self):
        expected = {"Backlog": "Backlog", "To Do": "Todo", "In Progress": "In progress", "Testing": "In review",
                    "Chờ bạn": "Backlog", "Done": "Done", "Deployed": "Done"}
        for column in expected:
            self.github.card(column, status="Draft", closed=column in ("Done", "Deployed"))
        self.github.card("To Do", status=None)
        self.sync()
        cards = list(self.github.cards.values())
        self.assertEqual({c["column"]: c["status"] for c in cards[:7]}, expected)
        self.assertEqual(cards[7]["status"], "Todo")
        self.assertNotIn(sync.SET_BOARD, self.github.writes)

    def test_issue_side_edit_is_overwritten(self):
        card = self.github.card("Testing", status="In review", sprint="s2")
        self.sync()
        card["status"] = "Todo"
        self.sync()
        self.assertEqual((card["column"], card["status"]), ("Testing", "In review"))

    def test_not_planned_and_duplicate_stay_when_finished(self):
        for status in ("Not planned", "Duplicate"):
            self.github.card("Done", status=status, closed=True)
            self.github.card("Deployed", status=status, closed=True)
        self.sync()
        self.sync()
        self.assertEqual(self.github.writes, [])

    def test_reopened_issue_waits_in_backlog_on_second_pass(self):
        card = self.github.card("Done", status="In progress", sprint="s1")
        self.sync()
        self.assertEqual(self.github.writes, [])
        self.sync()
        self.assertEqual(card, {"column": "Backlog", "status": "Backlog", "closed": False, "sprint": None})

    def test_reopened_needs_two_passes_in_a_row(self):
        card = self.github.card("Done", status="In progress")
        self.sync()
        card["closed"], card["status"] = True, "Done"  # GitHub closed it in between
        self.sync()
        card["closed"], card["status"] = False, "Todo"
        self.sync()
        self.assertEqual(card["column"], "Done")

    def test_open_card_moved_to_deployed_is_closed_and_stays_there(self):
        card = self.github.card("Deployed", status="In review", sprint="s2")
        self.sync()
        self.assertEqual((card["status"], card["closed"]), ("Done", True))
        card["column"] = "Done"  # GitHub moves the card of every issue that closes
        self.sync()
        self.sync()
        self.assertEqual(card, {"column": "Deployed", "status": "Done", "closed": True, "sprint": "s2"})

    def test_issue_reopened_after_deploy_goes_to_backlog(self):
        card = self.github.card("Deployed", status="Done", closed=True)
        self.sync()
        card["closed"], card["status"] = False, "Todo"
        self.sync()
        self.assertEqual(card["column"], "Deployed")
        self.sync()
        self.assertEqual((card["column"], card["status"], card["closed"]), ("Backlog", "Backlog", False))

    def test_closed_issue_outside_done_waits_before_reopening(self):
        card = self.github.card("In Progress", status="Done", closed=True, sprint="s2")
        self.sync()
        self.assertEqual(self.github.writes, [])
        self.sync()
        self.assertEqual((card["column"], card["status"], card["closed"]),
                         ("In Progress", "In progress", False))

    def test_sprint_follows_column(self):
        for column, before, after in (
                ("In Progress", None, "s2"), ("Testing", None, "s2"), ("Chờ bạn", None, "s2"),
                ("In Progress", "s1", "s1"), ("To Do", "s2", None), ("Backlog", "s2", None),
                ("Done", "s1", "s1"), ("Done", None, None)):
            with self.subTest(column=column, before=before):
                self.github = FakeGitHub()
                card = self.github.card(column, closed=column == "Done", sprint=before)
                self.sync()
                self.assertEqual(card["sprint"], after)

    def test_new_week_moves_only_cards_being_worked_on(self):
        self.github = FakeGitHub(sprints=[LAST_WEEK])
        cards = [self.github.card(c, closed=c == "Done", sprint="s1") for c in COLUMNS]
        self.call(sync.sprint_pass, {})
        self.assertEqual([s["title"] for s in self.github.sprints], ["Sprint 1", "Sprint 2"])
        self.assertEqual([c["sprint"] for c in cards], ["s1", "s1", "s2", "s2", "s2", "s1", "s1"])

    def test_missing_column_is_reported_and_nothing_is_written(self):
        for missing in COLUMNS:
            with self.subTest(missing=missing):
                self.github = FakeGitHub(columns=[c for c in COLUMNS if c != missing],
                                         sprints=[LAST_WEEK])
                self.github.card("In Progress", sprint="s1")
                self.github.card("To Do", sprint="s1")
                log = self.run_main()
                self.assertIn(f"::error::project 2: Status column(s) missing: {missing}.", log)
                self.assertEqual(self.github.writes, [])

    def test_only_new_open_issues_off_the_board_are_added(self):
        self.github.issue()
        self.github.issue(on_board=True)
        self.github.issue(state="CLOSED")
        log = self.call(sync.add_pass, {"since": sync.iso(datetime.now(timezone.utc)), "done": {}})
        self.assertEqual({k: c["column"] for k, c in self.github.cards.items()}, {"new0": "Backlog"})
        self.assertNotIn("secret-repo", log)

    def test_issue_made_seconds_ago_is_left_to_the_next_pass(self):
        self.github.issue(age=5)
        state = {"since": sync.iso(datetime.now(timezone.utc)), "done": {}}
        self.call(sync.add_pass, state)
        self.assertEqual(self.github.writes, [])
        made = datetime.now(timezone.utc) - timedelta(seconds=90)
        self.github.new_issues[0]["createdAt"] = sync.iso(made)
        self.call(sync.add_pass, state)
        self.assertEqual([c["column"] for c in self.github.cards.values()], ["Backlog"])

    def test_dry_run_counts_without_writing(self):
        self.set(DRY_RUN=True)
        self.github.card("Testing")
        self.github.card("To Do", sprint="s2")
        log = self.run_main()
        self.assertIn("would change status of 2 issue(s) (In review 1, Todo 1)", log)
        self.assertIn("would change sprint of 2 card(s) (1 assigned, 1 cleared)", log)
        self.assertEqual(self.github.writes, [])


if __name__ == "__main__":
    unittest.main()
