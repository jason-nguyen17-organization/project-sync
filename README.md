# project-sync

A scheduled GitHub Actions workflow that keeps organization projects 2 and 5
and their issues in step, each by the same rules. The board is the source of truth: move the card, not the issue
status.

## What it does

Each pass (about one a minute) copies every card's column to the status of its
issue, including cards it has never seen before:

| Board column | Issue status |
|---|---|
| Backlog (the owner's own list; nobody works on it) | Backlog |
| To Do | Todo |
| In Progress | In progress |
| Testing | In review |
| Chờ bạn (waiting for the owner) | Backlog |
| Done | Done |
| Deployed (on the live server) | Done |

A status edited on the issue is overwritten by the next pass. An issue closed as
"Not planned" or "Duplicate" keeps that status while its card is in Done or
Deployed.

To Do means "start", so the script never puts a card there. It moves a card
itself in two cases only:

- A new open issue that is still not on the board a minute after it was made is
  added in Backlog. Until then an agent that made it can place the card itself.
- An issue that is open while its card is in Done for two passes in a row was
  reopened, so the card goes to Backlog. So does one reopened after its card was
  in Deployed.

Moving a card out of Done or Deployed to an earlier column reopens its closed
issue, also after two passes. Moving an open card straight to Deployed closes its
issue; GitHub then shows it in Done for a minute, until the next pass puts it back.

Sprints belong to cards in In Progress, Testing and Chờ bạn. A card there without
a sprint gets the current one, a Backlog or To Do card loses its sprint, and a Done or
Deployed card keeps the sprint it was finished in. On Monday (Vietnam time) the cards in those
three columns move to the new sprint.

If one of the seven columns is missing or renamed, the run reports it and writes
nothing. Comments and all other fields are never touched.

## Running it

- **Secret `ADD_TO_PROJECT_PAT`**: token that can read and write the
  organization's projects and issues. Without it the workflow does nothing.
- **Variable `SYNC_DRY_RUN`**: writing is on only when this is `false`. Otherwise
  every run just logs the changes it would make.

Preview the planned changes:

```bash
gh workflow run sync-status.yml -f dry_run=true
```

`backfill=true` adds all existing open issues that are not on the board. It is
only needed once, for a new board.

This repository is public, so logs hold only counts, project numbers, and column
and status names. See the docstring in `scripts/sync-status.py` for all settings.

## Tests

They run without a network connection or a token:

```bash
python3 -m unittest discover tests
```
