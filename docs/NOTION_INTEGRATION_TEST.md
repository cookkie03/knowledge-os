# Notion integration test, on this machine

The automated tests simulate the Notion API. This procedure checks the same
behaviour against real **test** workspaces. Only their owner can run it,
because it needs their tokens. It uses its own configuration and database, so
it never touches your real index, and it only reads from Notion.

Allow about 30 minutes. Do not paste tokens, page titles or identifiers into
an issue: report only the results table at the end.

## 1. Prepare two test workspaces

In each workspace (called A and B here), create an internal integration in the
[Developer portal](https://app.notion.com/developers/connections) with only the
**Read content** capability, plus user information without e-mail addresses if
you want people's names. Then build this in A:

- a page **Area** with some text, a table, a toggle with text inside, an
  uploaded file, a web bookmark and a mention of another page;
- under **Area**, a page created *inside the toggle*, and a page **Skip**;
- under **Area**, a database with at least 3 rows and these properties: status,
  date, a relation to a second database, a rollup and a formula;
- outside **Area**, a page **Elsewhere**;
- a page **Private** that you do not share, mentioned in **Area**.

In B, create two pages with any text. Share **Area** and **Elsewhere** (A) and
both pages (B) with the integration of their workspace: open the page, then
••• > Connections. For full paging coverage, use an A with more than 100 pages.

## 2. Prepare an isolated setup

```bash
mkdir -p ~/kos-notion-test && chmod 700 ~/kos-notion-test
```

Save each token in its own file, `~/kos-notion-test/a.token` and
`~/kos-notion-test/b.token`, with an editor (not with `echo`, which leaves the
token in the shell history), then:

```bash
chmod 600 ~/kos-notion-test/*.token
```

Write `~/kos-notion-test/config.toml`, with the addresses of **Area** and
**Skip** (••• > Copy link). Sources are read from this file only the first
time; to change them later, delete `~/kos-notion-test/data` and start again.

```toml
data_dir = "~/kos-notion-test/data"

[embedding]
provider = "hash"          # fast stand-in: this test is not about search quality
model = "hash-test"
dimensions = 64

[[sources]]
name = "a"
type = "notion"
token_file = "~/kos-notion-test/a.token"

[[sources]]
name = "b"
type = "notion"
token_file = "~/kos-notion-test/b.token"

[[sources]]
name = "a-area"
type = "notion"
token_file = "~/kos-notion-test/a.token"
include_pages = ["ADDRESS OF AREA"]
exclude_pages = ["ADDRESS OF SKIP"]
```

In the terminal you use for the test:

```bash
export KOS_CONFIG=~/kos-notion-test/config.toml
```

Every `kos` command below needs that variable; without it, `kos` works on your
real index. Check it now: the database path must be inside `kos-notion-test`.
The warning that `config.toml` still lists sources is expected here.

```bash
kos doctor
```

To test a branch before it is merged, run `python -m knowledge_os` from a
checkout of that branch, with its `src` folder in `PYTHONPATH`, in place of `kos`.

## 3. Run the checks

Wait two minutes after your last edit in Notion before each sync: Notion
rounds edit times to the minute, so a page edited moments ago is deliberately
read once more. Notion's listing can also lag behind by a few minutes: if checks
8 to 11 show 0 instead of 1, wait and run the same command again.

| # | Do | Expect |
|---|---|---|
| 1 | `kos ingest a b a-area` | `a`, `b` and `a-area` end with `done`; `failed` is 0 |
| 2 | `kos status` | separate document counts for the three sources |
| 3 | `kos ingest a b a-area` again | `added`, `updated`, `deleted` and `embedded_chunks` are all 0 |
| 4 | `kos search "WORDS FROM THE TOGGLE" --keyword --json` | the page is found; its `location` names the workspace |
| 5 | `kos search "TITLE OF A ROW" --keyword --json`, then `kos show DOCUMENT_ID --json` | the text has the status, date, relation (by title), rollup and formula |
| 6 | the same for **Skip** and **Elsewhere** with `--source a-area` | not found there; found with `--source a` |
| 7 | `kos show` on **Area** | the file appears as a link without `X-Amz-`; the content of **Private** is nowhere |
| 8 | edit one page, wait, `kos ingest a` | `updated` is 1 |
| 9 | rename one page, wait, `kos ingest a` | `updated` is 1, `added` and `deleted` are 0 |
| 10 | move one page to the trash, `kos ingest a` | `deleted` is 1 |
| 11 | stop sharing **Elsewhere**, `kos ingest a` | `deleted` is 1 |
| 12 | disconnect the network, `kos ingest a` | an error after about half a minute; `kos status` shows the same documents |
| 13 | press Ctrl+C during a first sync (delete `data` first), then run it again | the second run adds only what was missing |
| 14 | stop sharing **Area**, `kos ingest a-area` | a message that the area is not visible; `deleted` is 0. Share it again afterwards |
| 15 | regenerate B's token in Notion without changing `b.token`, `kos ingest a b` | `b` fails with "refused the token", `a` completes, `b` keeps its documents |
| 16 | save the new token in `b.token`, `kos ingest b` | everything `unchanged` |

A rate limit cannot be provoked politely; the offline tests cover it.

## 4. Check that no token leaked

Both commands must print nothing:

```bash
grep -rlaF -f ~/kos-notion-test/a.token ~/kos-notion-test/data
```

```bash
grep -rlaF -f ~/kos-notion-test/b.token ~/kos-notion-test/data
```

## 5. Clean up

Delete the two test integrations in Notion, then the folder:

```bash
rm -r ~/kos-notion-test
```

Close the terminal, or run `unset KOS_CONFIG`.

## 6. Report

Copy this into the issue, without names or identifiers:

| Item | Result |
|---|---|
| Date and commit tested | |
| Pages in A and B | |
| Checks passed (1 to 16) | |
| Checks failed, with the message (names removed) | |
| Time of the first and of the second sync | |

Expected times, from the request limit of 3 per second: a scan takes one
request per 100 pages plus at least one per database, and a first sync one more
per page. So 500 pages take about 3 minutes of requests, and a sync without
changes a few seconds. With the real model, add 1 to 4 seconds per new passage
on a small CPU.
