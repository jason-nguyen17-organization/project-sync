#!/usr/bin/env python3
"""Copy project Status to issue status, add new issues, and keep sprints.

Only the projects listed in PROJECTS are ever read or written; every step
below ignores the organization's other projects.

The board is the source of truth. People and agents move cards on it; the
issue's repository status is only a copy, so a status edited on the issue is
overwritten by the next pass:

  Backlog      -> Backlog       (the owner's own list; nobody works on it)
  To Do        -> Todo
  In Progress  -> In progress
  Testing      -> In review
  Chờ bạn      -> Backlog       (waiting for the project owner)
  Done         -> Done
  Deployed     -> Done          (finished and on the live server)

A card is copied the first time it is seen. An issue closed as "Not planned"
or "Duplicate" keeps that status while its card is in Done or Deployed. A card with no
Status, or in any other column, is left alone, as are archived cards.

To Do means "start": only a person or an agent puts a card there, never this
script. Columns: the script changes a card's column in these two cases, and
puts a card back in Deployed as described below.

  1. An open issue created since the last pass in a repository linked to the
     project (a repository's Projects tab -> Link a project), and not on the
     board a minute after it was made, is added in Backlog. Items removed from a board are not re-added.
  2. An issue that is open while its card is in Done for two passes in a row
     was reopened, so the card goes to Backlog. The same holds for a card that
     stood in Deployed with a closed issue. The first pass only notes
     it: GitHub takes a few seconds to close the issue of a card that has just
     reached Done.

The reverse case waits the same way. A closed issue whose card is not in Done
is normally about to be moved there by GitHub; only if the card is still
outside Done on the next pass is the status copied, which reopens the issue.

An open issue whose card is moved straight to Deployed is closed. GitHub then
puts the card in Done, as it does for every issue that closes, so the next pass
puts it back in Deployed.

Sprints: only cards in In Progress, Testing and Chờ bạn belong to a sprint. A
card there without one gets the sprint running today, a Backlog or To Do card
loses its sprint, and a Done or Deployed card keeps the one it was finished in. On the first
run of each week (Monday, Vietnam time) the week's sprint is created if missing
("Sprint N" -> "Sprint N+1", same length) and the cards in those three columns
move to it from past sprints. While nothing on the project has changed since
the start of the previous week, no sprint is created. A project that never had
a sprint is skipped. Existing sprints keep their IDs, so no card loses its value.

Backfill: with BACKFILL on, the run first adds every open issue of the linked
repositories that is not on the board yet, archived cards included, in Backlog.
Running it again only adds what is still missing, which includes cards people
removed on purpose.

Checking: each pass starts by checking that every listed project has the seven
columns above. If one is missing, the pass reports it and writes nothing.

Never touched: comments, any other field, and the options, fields and views of
the project, apart from adding the weekly sprint.

Errors: reads are retried with backoff on HTTP 5xx and network failures.
Writes are never resent, since a failed one may still have been applied; the
next pass reads the current state and does whatever is still missing.

Logs are public, so they hold only counts, project numbers, and column and
status names. GraphQL error messages can quote repository names, so only their
type is reported.

Env:
  GH_TOKEN       token that can read/write the org's projects and issues
  ORG            organization login (default: jason-nguyen17-organization)
  PROJECTS       space-separated project numbers; nothing else is touched
  SNAPSHOT       path of the file remembering which cards wait for a second
                 pass (default: state/snapshot.json)
  ADDED          auto-add state file path (default: state/added.json)
  SPRINTS        sprint state file path (default: state/sprints.json)
  TODAY          override today's date (YYYY-MM-DD) to test the sprint steps
  ADD_PULL_REQUESTS  "true" also adds new open pull requests (default: false)
  BACKFILL       "true" adds existing open issues once (default: false)
  DRY_RUN        writes only when "false"; anything else just logs planned
                 changes (default: true)
  ITERATIONS     passes per run (default: 1)
  INTERVAL       seconds between passes (default: 60)
"""
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

ORG = os.environ.get("ORG", "jason-nguyen17-organization")
PROJECTS = [int(p) for p in os.environ["PROJECTS"].split()]
SNAPSHOT = os.environ.get("SNAPSHOT", "state/snapshot.json")
ADDED = os.environ.get("ADDED", "state/added.json")
SPRINTS = os.environ.get("SPRINTS", "state/sprints.json")
TODAY = os.environ.get("TODAY")
SPRINT_TZ = timezone(timedelta(hours=7))  # weeks start Monday 00:00 in Vietnam
ADD_PULL_REQUESTS = os.environ.get("ADD_PULL_REQUESTS", "false") == "true"
BACKFILL = os.environ.get("BACKFILL", "false") == "true"
# Look back this far on every pass, skipping items already handled, so an
# item created while a run was starting or failing is still picked up.
ADD_OVERLAP_SECONDS = 1800
# An agent that opens an issue places its card itself a few seconds later. An
# issue younger than this is left to the next pass, so the two never collide.
ADD_MIN_AGE_SECONDS = 60
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() != "false"
ITERATIONS = int(os.environ.get("ITERATIONS", "1"))
INTERVAL = int(os.environ.get("INTERVAL", "60"))
RETRY_DELAYS = (2, 5, 15)  # seconds before each retry of a failed read
WRITE_DELAY = 1  # seconds after each write, to stay below GitHub's burst limit

BACKLOG, TO_DO, DONE, DEPLOYED = "Backlog", "To Do", "Done", "Deployed"
ISSUE_STATUS = {BACKLOG: "Backlog", TO_DO: "Todo", "In Progress": "In progress", "Testing": "In review",
                "Chờ bạn": "Backlog", DONE: "Done", DEPLOYED: "Done"}  # board column -> issue status
SPRINT_COLUMNS = ("In Progress", "Testing", "Chờ bạn")
FINISHED = (DONE, DEPLOYED)  # columns of a closed issue
KEEP_WHEN_DONE = ("Not planned", "Duplicate")

ITEMS_QUERY = """
query($org: String!, $number: Int!, $after: String) {
  organization(login: $org) {
    projectV2(number: $number) {
      id
      field(name: "Status") {
        ... on ProjectV2SingleSelectField { id options { id name } }
      }
      fields(first: 50) {
        nodes {
          ... on ProjectV2IterationField {
            id name
            configuration { iterations { id startDate duration } }
          }
        }
      }
      items(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isArchived
          content {
            ... on Issue {
              id state status { name }
              repository { planningStatuses(first: 20) { nodes { id name } } }
            }
          }
          status: fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          sprint: fieldValueByName(name: "Sprint") {
            ... on ProjectV2ItemFieldIterationValue { iterationId }
          }
        }
      }
    }
  }
}"""

SET_BOARD = """
mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item,
    fieldId: $field, value: {singleSelectOptionId: $option}}) { projectV2Item { id } }
}"""

SET_ISSUE = """
mutation($issue: ID!, $status: ID!) {
  setIssueStatus(input: {issueId: $issue, statusId: $status}) { issue { id } }
}"""


LINKED_QUERY = """
query($org: String!, $number: Int!) {
  organization(login: $org) {
    projectV2(number: $number) {
      id number closed
      field(name: "Status") {
        ... on ProjectV2SingleSelectField { id options { id name } }
      }
      repositories(first: 100) { nodes { nameWithOwner } }
    }
  }
}"""

# Read each linked repository directly: search does not return private
# repositories' issues for the fine-grained token the workflow uses.
NEW_CONTENT_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    issues(first: 30, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes {
        id createdAt state
        projectItems(first: 50, includeArchived: true) { nodes { project { id } } }
      }
    }
    pullRequests(first: 30, orderBy: {field: CREATED_AT, direction: DESC}) {
      nodes {
        id createdAt state
        projectItems(first: 50, includeArchived: true) { nodes { project { id } } }
      }
    }
  }
}"""

OPEN_ISSUES_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $after, states: OPEN,
           orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        projectItems(first: 50, includeArchived: true) { nodes { project { id } } }
      }
    }
  }
}"""

ADD_ITEM = """
mutation($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $content}) {
    item {
      id
      fieldValueByName(name: "Status") {
        ... on ProjectV2ItemFieldSingleSelectValue { name }
      }
    }
  }
}"""


CHECK_QUERY = """
query($org: String!, $number: Int!) {
  organization(login: $org) {
    projectV2(number: $number) {
      field(name: "Status") {
        ... on ProjectV2SingleSelectField { options { name } }
      }
      sprint: field(name: "Sprint") {
        ... on ProjectV2IterationField {
          configuration { iterations { id } completedIterations { id } }
        }
      }
      items { totalCount }
      repositories(first: 100) {
        totalCount
        nodes { issues(states: OPEN) { totalCount } }
      }
    }
  }
}"""

SPRINT_PROJECT_QUERY = """
query($org: String!, $number: Int!) {
  organization(login: $org) {
    projectV2(number: $number) {
      id number closed
      fields(first: 50) {
        nodes {
        ... on ProjectV2IterationField {
          id name
          configuration {
            duration
            iterations { id title startDate duration }
            completedIterations { id title startDate duration }
          }
        }
        }
      }
    }
  }
}"""

SPRINT_ITEMS_QUERY = """
query($project: ID!, $after: String) {
  node(id: $project) {
    ... on ProjectV2 {
      items(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id updatedAt isArchived
          content {
            ... on Issue { updatedAt }
            ... on PullRequest { updatedAt }
            ... on DraftIssue { updatedAt }
          }
          sprint: fieldValueByName(name: "Sprint") {
            ... on ProjectV2ItemFieldIterationValue { iterationId }
          }
          status: fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
        }
      }
    }
  }
}"""

SET_SPRINTS = """
mutation($field: ID!, $start: Date!, $duration: Int!, $iterations: [ProjectV2Iteration!]!) {
  updateProjectV2Field(input: {fieldId: $field, iterationConfiguration: {
      startDate: $start, duration: $duration, iterations: $iterations}}) {
    projectV2Field {
      ... on ProjectV2IterationField {
        configuration { iterations { id startDate } }
      }
    }
  }
}"""

SET_ITEM_SPRINT = """
mutation($project: ID!, $item: ID!, $field: ID!, $iteration: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item,
      fieldId: $field, value: {iterationId: $iteration}}) {
    clientMutationId
  }
}"""

CLEAR_ITEM_FIELD = """
mutation($project: ID!, $item: ID!, $field: ID!) {
  clearProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item,
      fieldId: $field}) {
    clientMutationId
  }
}"""


def send(request):
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def is_transient(error):
    """True for HTTP 5xx and network failures that a later attempt may not hit."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500
    if isinstance(getattr(error, "reason", error), ssl.SSLCertVerificationError):
        return False
    return isinstance(error, (OSError, http.client.HTTPException))


def describe(error):
    """A GraphQL error without its message, which can quote private names."""
    extensions = error.get("extensions") or {}
    kind = error.get("type") or extensions.get("code") or "unknown"
    if extensions.get("fieldName"):  # the query uses a field this API lacks
        kind += f" {extensions.get('typeName')}.{extensions['fieldName']}"
    path = ".".join(str(p) for p in error.get("path") or [])
    return f"GraphQL error: {kind}" + (f" at {path}" if path else "")


def graphql(query, **variables):
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                 "Content-Type": "application/json"},
    )
    # Resend reads only: a write that failed may still have been applied.
    delays = RETRY_DELAYS if query.lstrip().startswith("query") else ()
    for delay in (*delays, None):
        try:
            body = send(request)
            break
        except Exception as error:
            if delay is None or not is_transient(error):
                raise
            print(f"read failed ({type(error).__name__}), retrying in {delay}s")
            time.sleep(delay)
    if body.get("errors"):
        raise RuntimeError(describe(body["errors"][0]))
    return body["data"]


def write(mutation, **variables):
    """Send one mutation, or nothing in a dry run."""
    if DRY_RUN:
        return None
    data = graphql(mutation, **variables)
    time.sleep(WRITE_DELAY)
    return data


def load_project(number):
    """Return (project, cards), without archived cards and ones the token can't read."""
    after, cards = None, []
    while True:
        data = graphql(ITEMS_QUERY, org=ORG, number=number, after=after)
        project = data["organization"]["projectV2"]
        page = project["items"]
        for node in page["nodes"]:
            content = node["content"]
            if content is None or node["isArchived"]:
                continue
            # Only an issue has a status to copy to; drafts and PRs are empty here.
            statuses = (content.get("repository") or {}).get("planningStatuses") or {}
            cards.append({
                "id": node["id"],
                "column": (node["status"] or {}).get("name"),
                "sprint": (node["sprint"] or {}).get("iterationId"),
                "issue": content.get("id"),
                "closed": content.get("state") == "CLOSED",
                "status": (content.get("status") or {}).get("name"),
                "status_ids": {s["name"]: s["id"] for s in statuses.get("nodes") or []},
            })
        if not page["pageInfo"]["hasNextPage"]:
            return project, cards
        after = page["pageInfo"]["endCursor"]


def check_pass():
    """Report whether each project has what the other steps need.

    Returns False if any of the seven columns is missing; nothing may be written then.
    """
    ready = True
    for number in PROJECTS:
        project = graphql(CHECK_QUERY, org=ORG, number=number)["organization"]["projectV2"]
        names = [o["name"] for o in (project["field"] or {}).get("options", [])]
        missing = [name for name in ISSUE_STATUS if name not in names]
        extra = sum(name not in ISSUE_STATUS for name in names)
        config = (project["sprint"] or {}).get("configuration")
        sprints = (f"{len(config['iterations'])} current or upcoming, "
                   f"{len(config['completedIterations'])} completed" if config else "no Sprint field")
        repos = project["repositories"]
        open_issues = sum(repo["issues"]["totalCount"] for repo in repos["nodes"] if repo)
        print(f"check: project {number}: {len(ISSUE_STATUS) - len(missing)} of "
              f"{len(ISSUE_STATUS)} columns found, {extra} other option(s); sprints: {sprints}")
        print(f"check: project {number}: {repos['totalCount']} linked repository(ies) with "
              f"{open_issues} open issue(s); {project['items']['totalCount']} item(s) on the board")
        if missing:
            ready = False
            # "::error::" also shows the message on the run's summary page.
            print(f"::error::project {number}: Status column(s) missing: {', '.join(missing)}. "
                  "Nothing is written until they are back.")
    return ready


def decide(card, noted, sprint_id):
    """Return the changes a card needs: any of "column", "status" and "sprint".

    `noted` is what the previous pass noted about the card. "note" in the result
    is kept for the next pass. "closed" and "reopened" mean the card and its
    issue disagree about being done; the first time that is seen nothing else
    changes, since GitHub may be about to settle it.
    """
    column, changes = card["column"], {}
    if column not in ISSUE_STATUS:
        return changes
    if card["issue"]:
        if column == DEPLOYED and not card["closed"] and noted not in ("deployed", "reopened"):
            return {"note": "deploying", "status": ISSUE_STATUS[DEPLOYED]}  # moved here while open
        if column == DONE and card["closed"] and noted == "deploying":
            return {"note": "deployed", "column": DEPLOYED}  # closing the issue moved the card
        if column == DEPLOYED and card["closed"]:
            changes["note"] = "deployed"  # tells a reopened issue from a card that has just arrived
        if card["closed"] != (column in FINISHED):
            changes["note"] = "closed" if card["closed"] else "reopened"
            if noted != changes["note"]:
                return changes
            if changes["note"] == "reopened":
                column = changes["column"] = BACKLOG
        target = ISSUE_STATUS[column]
        kept = column in FINISHED and card["status"] in KEEP_WHEN_DONE
        # Setting a status also reopens the issue, so a closed one needs it regardless.
        if (card["status"] != target and not kept) or changes.get("note") == "closed":
            changes["status"] = target
    if column in SPRINT_COLUMNS and not card["sprint"] and sprint_id:
        changes["sprint"] = sprint_id
    elif column in (BACKLOG, TO_DO) and card["sprint"]:
        changes["sprint"] = None
    return changes


def sync_pass(snapshot):
    """Copy each card's column to its issue, and fix reopened cards and sprints."""
    notes = {}
    for number in PROJECTS:
        project, cards = load_project(number)
        options = {o["name"]: o["id"] for o in project["field"]["options"]}
        sprint_field, sprint = current_sprint(project)
        plans = []
        for card in cards:
            changes = decide(card, snapshot.get(card["id"]), sprint["id"] if sprint else None)
            if "status" in changes and changes["status"] not in card["status_ids"]:
                print(f"  warning: a repository has no issue status {changes['status']!r}")
                del changes["status"]
            if "note" in changes:
                notes[card["id"]] = changes["note"]
            plans.append((card, changes))

        # Columns first: the board is the source of truth, so leave as little
        # time as possible for someone to move a card after it was read.
        moved = [(card, changes["column"]) for card, changes in plans if "column" in changes]
        for card, column in moved:
            write(SET_BOARD, project=project["id"], item=card["id"],
                  field=project["field"]["id"], option=options[column])
        reopened = [card for card, column in moved if column == BACKLOG]
        statuses, reopens, assigned, cleared = {}, 0, 0, 0
        for card, changes in plans:
            if "status" in changes:
                target = changes["status"]
                statuses[target] = statuses.get(target, 0) + 1
                reopens += card["closed"] and target != ISSUE_STATUS[DONE]
                write(SET_ISSUE, issue=card["issue"], status=card["status_ids"][target])
            if changes.get("sprint"):
                assigned += 1
                write(SET_ITEM_SPRINT, project=project["id"], item=card["id"],
                      field=sprint_field["id"], iteration=changes["sprint"])
            elif "sprint" in changes:
                cleared += 1
                write(CLEAR_ITEM_FIELD, project=project["id"], item=card["id"],
                      field=sprint_field["id"])

        waiting = sum(changes.get("note") in ("closed", "reopened") and len(changes) == 1
                      for _, changes in plans)
        unknown = sum(card["column"] not in ISSUE_STATUS for card in cards)
        detail = ", ".join(f"{name} {n}" for name, n in sorted(statuses.items())) or "none"
        verb = "would change" if DRY_RUN else "changed"
        print(f"project {number}: {len(cards)} card(s) read, {unknown} without a known column")
        print(f"project {number}: {verb} column of {len(reopened)} card(s) "
              f"(reopened issue, Done or Deployed -> Backlog), {len(moved) - len(reopened)} put back in Deployed; "
              f"{waiting} waiting for a second pass")
        print(f"project {number}: {verb} status of {sum(statuses.values())} issue(s) "
              f"({detail}); {reopens} of them reopened")
        print(f"project {number}: {verb} sprint of {assigned + cleared} card(s) "
              f"({assigned} assigned, {cleared} cleared)")
    # Replace rather than merge: a note only counts for the very next pass.
    snapshot.clear()
    snapshot.update(notes)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def current_day():
    return date.fromisoformat(TODAY) if TODAY else datetime.now(SPRINT_TZ).date()


def current_sprint(project):
    """The project's Sprint field and the sprint running today, if any."""
    field = next((f for f in project["fields"]["nodes"] if f.get("name") == "Sprint"), None)
    if not field:
        return None, None
    today = current_day()
    for sprint in field["configuration"]["iterations"]:
        start = date.fromisoformat(sprint["startDate"])
        if start <= today < start + timedelta(days=sprint["duration"]):
            return field, sprint
    return field, None


def on_board(content, project):
    """True if an issue/PR has a card on the project, archived ones included."""
    return any(item["project"]["id"] == project["id"]
               for item in content["projectItems"]["nodes"] if item and item["project"])


def add_card(project, content_id):
    """Add an issue/PR to a project in Backlog, whose cards have no sprint."""
    data = write(ADD_ITEM, project=project["id"], content=content_id)
    if data is None:
        return
    item = data["addProjectV2ItemById"]["item"]
    # A value here means someone added the card moments ago; leave their column.
    if not item["fieldValueByName"]:
        options = {o["name"]: o["id"] for o in project["field"]["options"]}
        write(SET_BOARD, project=project["id"], item=item["id"],
              field=project["field"]["id"], option=options[BACKLOG])


def backfill_pass():
    """Add every open issue of the linked repositories that is not on the board."""
    added = present = 0
    for number in PROJECTS:
        project = graphql(LINKED_QUERY, org=ORG, number=number)["organization"]["projectV2"]
        if project["closed"]:
            continue
        for repo in project["repositories"]["nodes"]:
            owner, name = repo["nameWithOwner"].split("/")
            # Read every page first: adding cards must not disturb the paging.
            issues, after = [], None
            while True:
                page = graphql(OPEN_ISSUES_QUERY, owner=owner, name=name,
                               after=after)["repository"]["issues"]
                issues += page["nodes"]
                if not page["pageInfo"]["hasNextPage"]:
                    break
                after = page["pageInfo"]["endCursor"]
            for issue in issues:
                if on_board(issue, project):
                    present += 1
                    continue
                add_card(project, issue["id"])
                added += 1
    print(f"backfill: {added} open issue(s) {'would be added' if DRY_RUN else 'added'}, "
          f"{present} already on the board")


def add_pass(state):
    """Add open issues created since the last pass to their linked projects."""
    now = datetime.now(timezone.utc)
    if "since" not in state:
        state["since"], state["done"] = iso(now), {}
        print("auto-add: starting from now")
        return
    since = datetime.strptime(state["since"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    window_start = iso(since - timedelta(seconds=ADD_OVERLAP_SECONDS))
    settled = iso(now - timedelta(seconds=ADD_MIN_AGE_SECONDS))

    projects_by_repo = {}
    for number in PROJECTS:
        project = graphql(LINKED_QUERY, org=ORG, number=number)["organization"]["projectV2"]
        if project["closed"]:
            continue
        for repo in project["repositories"]["nodes"]:
            projects_by_repo.setdefault(repo["nameWithOwner"], []).append(project)

    added = 0
    for repo_name, projects in projects_by_repo.items():
        owner, name = repo_name.split("/")
        repo = graphql(NEW_CONTENT_QUERY, owner=owner, name=name)["repository"]
        contents = repo["issues"]["nodes"]
        if ADD_PULL_REQUESTS:
            contents += repo["pullRequests"]["nodes"]
        for content in contents:
            if content["createdAt"] < window_start or content["id"] in state["done"]:
                continue
            if content["createdAt"] > settled:
                continue
            # One closed before it got a card would only be taken for a reopened one.
            if content["state"] != "OPEN":
                continue
            for project in projects:
                if not on_board(content, project):
                    added += 1
                    add_card(project, content["id"])
            state["done"][content["id"]] = iso(now)

    # Forget handled items once they fall out of the look-back window.
    cutoff = iso(now - timedelta(seconds=2 * ADD_OVERLAP_SECONDS))
    state["done"] = {k: v for k, v in state["done"].items() if v >= cutoff}
    state["since"] = iso(now)
    print(f"auto-add: {added} item(s) {'would be added' if DRY_RUN else 'added'}")


def next_sprint_title(title, start):
    match = re.match(r"^(.*?)(\d+)$", title)
    return f"{match.group(1)}{int(match.group(2)) + 1}" if match else f"Sprint {start}"


def sprint_pass(state):
    """Start the week's sprint and move the cards being worked on into it."""
    today = current_day()
    monday = today - timedelta(days=today.weekday())
    week = monday.isoformat()
    week_start = datetime.combine(monday - timedelta(days=7), datetime.min.time(), SPRINT_TZ)
    active_since = iso(week_start.astimezone(timezone.utc))

    for number in PROJECTS:
        project = graphql(SPRINT_PROJECT_QUERY, org=ORG, number=number)["organization"]["projectV2"]
        field = next((f for f in project["fields"]["nodes"] if f.get("name") == "Sprint"), None)
        if project["closed"] or not field or state.get(project["id"]) == week:
            continue
        config = field["configuration"]
        sprints = config["completedIterations"] + config["iterations"]
        current = next((i for i in sprints if i["startDate"] == week), None)
        ended = max((i for i in sprints if i["startDate"] < week),
                    key=lambda i: i["startDate"], default=None)
        if ended is None or (date.fromisoformat(ended["startDate"])
                             + timedelta(days=ended["duration"]) > monday):
            state[project["id"]] = week  # never had a sprint, or one is still running
            continue

        items, after = [], None
        while True:
            page = graphql(SPRINT_ITEMS_QUERY, project=project["id"], after=after)["node"]["items"]
            items += [i for i in page["nodes"] if not i["isArchived"]]
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
        active = any(max(i["updatedAt"], (i["content"] or {}).get("updatedAt") or "") >= active_since
                     for i in items)
        if not active:
            # Not marked as handled, so the sprint starts once work resumes.
            print(f"sprint: project {project['number']}: no activity since last week, skipped")
            continue

        past = {i["id"] for i in sprints if i["startDate"] < week}
        carry = [i for i in items
                 if (i["sprint"] or {}).get("iterationId") in past
                 and (i["status"] or {}).get("name") in SPRINT_COLUMNS]
        title = current["title"] if current else next_sprint_title(ended["title"], week)
        verb = "would" if DRY_RUN else "did"
        print(f"sprint: project {project['number']}: {verb} "
              f"{'use the current' if current else 'create a'} sprint, move {len(carry)} item(s)")
        if DRY_RUN:
            continue
        if not current:
            keep = [{k: i[k] for k in ("id", "title", "startDate", "duration")} for i in sprints]
            new = {"title": title, "startDate": week, "duration": config["duration"]}
            result = write(SET_SPRINTS, field=field["id"],
                           start=min(i["startDate"] for i in sprints),
                           duration=config["duration"], iterations=keep + [new])
            current = next(i for i in result["updateProjectV2Field"]["projectV2Field"]
                           ["configuration"]["iterations"] if i["startDate"] == week)
        for item in carry:
            write(SET_ITEM_SPRINT, project=project["id"], item=item["id"],
                  field=field["id"], iteration=current["id"])
        state[project["id"]] = week


def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


def main():
    snapshot, added, sprints = load_json(SNAPSHOT), load_json(ADDED), load_json(SPRINTS)
    print(f"dry run: {DRY_RUN}, card(s) noted by the last run: {len(snapshot)}")
    for i in range(ITERATIONS):
        if i:
            time.sleep(INTERVAL)
        if not check_pass():
            continue
        if not i:
            try:
                sprint_pass(sprints)
            except Exception as error:  # keep syncing even if the sprint step fails
                print(f"sprint: failed: {error}")
            save_json(SPRINTS, sprints)
            if BACKFILL:
                backfill_pass()
        add_pass(added)
        save_json(ADDED, added)
        sync_pass(snapshot)
        save_json(SNAPSHOT, snapshot)


if __name__ == "__main__":
    sys.exit(main())
