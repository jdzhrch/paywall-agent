# Paywall Agent: architecture

Paywall Agent is a news outlet's own agent. Other agents, starting with a reader's personal assistant, ask it about the outlet's reporting over A2A. It answers with a signed source package: the exact sentences from the story, the document each sentence links to with the web archive's copy nearest publication day, dates, authors, correction status and usage terms. It asks one clarifying question when a request matches several distinct events, and it offers a related follow-up.

This document describes the public version, which any small newsroom on WordPress can deploy without writing code.

## 1. Goal and scope

A newsroom gets a server and an OpenAI key, fills in one config file, runs `init` once to import the archive and create the signing key, then starts the service.

In scope:

1. Every outlet-specific value lives in configuration.
2. A WordPress importer reads the site's public posts endpoint and builds the archive file. It pulls changed posts every 15 minutes and rebuilds the whole archive once a day.
3. An `open` access mode, so a free outlet does not have to hand out tokens.
4. `init` creates the signing key once; the service keeps using the same key.
5. Subscriber tokens are added and revoked one at a time.

Out of scope for this version: a WordPress plugin, integration with membership systems, capturing linked documents at publication time, persistent storage of conversations and packages, a hosted multi-tenant service, and model providers other than OpenAI.

## 2. Overall structure

```
The newsroom's WordPress site
   │  public posts endpoint (read only; incremental every 15 min, full rebuild daily)
   ▼
importer ──writes──▶ data/archive.db (one SQLite file with a full-text index)
                         ▲
                         │ read only; incremental writes are visible at once,
                         │ a full rebuild is picked up by reopening the file
caller agent ──A2A──▶ service: agent card / A2A conversation / package downloads
                         │
                         ├─▶ OpenAI (search plan, event and story choice, sentence choice)
                         ├─▶ web archive (where and when each linked document was captured)
                         └─▶ data/signing-key (Ed25519, never leaves the host)

The caller's verifier pins the public key from the agent card once, then checks each package.
```

| Module | Role |
|---|---|
| `server` | A2A endpoint, agent card, package downloads, cache of first replies for repeated messages. Card fields come from config. |
| `agent` | Conversation state and decisions, including the access mode. |
| `brain` | Model judgment. Prompts are templates filled with the outlet's name and coverage, plus optional search hints from config. |
| `sentences` | Sentence split with link positions. Input is the site's rendered HTML, so no shortcode stripping is applied. |
| `copies` | Web archive snapshot nearest publication for each linked document. |
| `signing` | Content ids and Ed25519 signatures. |
| `package` | Builds the package. Authors and canonical URL come from the archive; usage terms come from config. |
| `subscribers` | Token checks and rate caps; single-token add and revoke. |
| `verify` | Caller-side verifier: `pin` an outlet, then `check` packages. |
| `client` | Minimal A2A client for trying the service. |
| `transcript` | Private CLI conversation recordings with agent address, context ID and exact signed message text. |
| `archive` | Reads `data/archive.db`. |
| `importer` | Builds and updates `data/archive.db` from WordPress. |
| `config` | Loads and validates the TOML config. |
| `cli` | One `paywall-agent` command with subcommands. |

The model selects sentence numbers. Code copies the text, links, dates and correction note from the archive. Signed fields also include a hash of the conversation window. The package never copies caller or model prose into the evidence. The model lists the distinct events a request matches. Code decides whether to ask a clarifying question and writes it from a template.

## 3. Configuration

One TOML file. Python reads TOML without extra dependencies. Relative data paths start at the config file’s directory. Secrets for the service come from environment variables.

```toml
[outlet]
name = "Example Valley News"
site_url = "https://news.example.org"
agent_url = "https://agent.news.example.org"   # public address of this service
description = "Local news for Example Valley since 2012."
coverage = "Example Valley, its city council, schools and businesses"
example_question = "What has Example Valley News reported about the school budget?"
usage_terms = "You may quote these sentences with attribution and a link to the story."

[access]
mode = "subscribers"          # use "open" if your newsroom does not have a paywall
rate_overall_hour = 300
rate_per_caller_hour = 30     # subscribers mode only

[corrections]
correction_labels = ["Correction:", "Corrections:"]
editor_note_labels = ["Editor's note:", "Editor’s note:", "Editor's Note:", "Editor’s Note:", "Editors’ note:"]

[wordpress]
api_base = "https://news.example.org/wp-json"
post_types = ["posts"]
incremental_minutes = 15      # 0 turns incremental pulls off
full_rebuild_hours = 24       # 0 turns the in-service full rebuild off
request_delay_seconds = 0.5
strip_classes = ["wp-block-newspack-blocks-homepage-articles", "wp-block-latest-posts", "wp-block-rss", "jp-relatedposts", "sharedaddy", "wp-block-jetpack-related-posts"]

[model]
name = "gpt-6-sol"
reasoning = "low"             # use "" for a model without a reasoning option
search_hints = []             # optional lines for the search planner, such as local name variants

[copies]
fingerprint = true            # false when the web archive refuses downloads from the host's network

[server]
data_dir = "data"
port = 8080
log_format = "text"           # text or json
```

`wordpress.strip_classes` defaults to the list above when absent. A custom list replaces the default. Use `[]` to disable this filter.

The last paragraph with a correction label takes priority. If the story has no labelled correction, the last paragraph with an editor’s note label supplies the note.

Environment variables: `OPENAI_API_KEY` (required for `serve`); `WP_USER` and `WP_APP_PASSWORD` (optional, for full text behind a paywall); `PAYWALL_AGENT_SIGNING_KEY` (optional, for platforms with a secret manager; it takes precedence over the key file).

`init` and `serve` both validate the config. A missing field, an `agent_url` that is not https (localhost excepted) or an unknown mode stops the command with a message that names the field.

## 4. Archive file

`data/archive.db` is written by the importer and read by the service. SQLite 3.24.0 or later is required for upserts. The runtime also needs WAL and the FTS5 `unicode61` tokenizer with the `remove_diacritics 2` option. A service with an older archive schema requires a full import before startup.

```
stories(id INTEGER PRIMARY KEY,     -- WordPress post id
        url TEXT NOT NULL UNIQUE,   -- canonical address, from the endpoint's `link`
        title TEXT NOT NULL,
        published_at TEXT NOT NULL, -- UTC ISO 8601
        modified_at TEXT,
        authors TEXT NOT NULL,      -- JSON array of names
        body_html TEXT NOT NULL,    -- rendered body HTML after class filtering
        body_text TEXT NOT NULL,    -- extracted from body_html by one shared function
        body_normalized TEXT NOT NULL) -- normalized quotation text, stored at import
stories_fts USING fts5(title, body_text, content='stories', content_rowid='id',
                       tokenize='unicode61 remove_diacritics 2')
links(from_id INTEGER NOT NULL, to_id INTEGER NULL, to_url TEXT NOT NULL, anchor TEXT)
      -- same-host links with to_id set when the target resolves to a story
meta(key TEXT PRIMARY KEY, value TEXT)
      -- site_url, imported_at, covers_through, story_count, schema_version,
      -- high_water_modified, full_rebuilt_at
```

The service's archive interface covers what the agent uses:

- `search(queries, limit, cap)`: runs each FTS5 query; a malformed query falls back to a query built from its plain words; results are ranked by relevance, deduplicated and capped.
- `exact(needle)`: normalize the quotation and let SQLite find candidates in the stored normalized body. Check word boundaries on those candidates outside the archive lock and return confirmed matches newest first. Archive schema 2 adds the normalized column. FTS5 still serves keyword search.
- `related(id)`: the outlet's own stories this one links to and that link to it, from `links`.
- `story(id)`: title, URL, dates, authors, body HTML and body text.
- `covers_through`: the latest date the archive covers.

The file uses SQLite WAL mode. Incremental pulls write into the live file, and the service's read connection sees committed changes without reopening. A full rebuild replaces the file, so on access the service checks the file's identity (its device and inode) and swaps in a new connection under a lock when it changed. The check uses the inode because incremental writes also change the modification time. Each read checks the identity while it holds a shared file lock. The full importer takes the same lock exclusively, checkpoints the old WAL and replaces the file. The in-service schedule and manual imports use the same procedure.

Body text is extracted from HTML by a single function that the importer and the sentence splitter share, so sentences in a package match the archived body.

For a quotation check, the first confirmed story supplies the sentence or sentences that contain the quotation. The package preserves the original text. Only an empty confirmed search produces `no_quotation`. A same-host link is an outlet story if it resolves in the archive. Resolution drops only the tracking parameters `utm_*`, `fbclid`, `gclid`, `mc_cid`, `mc_eid`, `_ga` and `ref`. The next full rebuild refreshes link targets in existing archives. Other links, such as PDF uploads, are documents and can receive a web archive copy.

## 5. Importer

Source: `{api_base}/wp/v2/{post_type}?status=publish&per_page=100&page=N&orderby=id&order=asc&_embed=author`, limited with `_fields` to what is needed, paged by the total-pages response header.

The importer reads each post’s ID, canonical link, title, dates and rendered content. It requests `yoast_head_json.schema` and `yoast_head_json.author` and retains `_links` and `_embedded` so WordPress can embed authors.

If most story URL hosts in a full rebuild differ from `outlet.site_url`, the importer stops and keeps the current archive. A leading `www.` is optional for this check. Incremental batches can contain mostly partner-site links.

The first source with at least one name supplies the byline. The importer preserves the source order and removes duplicates.

1. Names in `coauthors`, either strings or objects with `display_name` or `name`. Integer IDs do not supply names.
2. The `author` field of an `Article` or `NewsArticle` node in the Yoast schema graph. An author reference can point to a `Person` node in that graph.
3. The plain `yoast_head_json.author` value.
4. Names in `_embedded.author`. The importer skips error entries.

The importer removes each element with a whole class name from `wordpress.strip_classes`, along with its contents, before it stores `body_html`. It derives the body text, search index and links from this HTML. Run a full import after an upgrade or a list change to apply the filter and refresh bylines across an existing archive.

The filter preserves surrounding HTML where it can identify the end of a malformed element. When a filtered element has no recoverable end, the importer discards the rest of the body and logs the post ID. The run summary counts affected posts, including posts that reappear unchanged in an incremental overlap.

Requests wait `request_delay_seconds` between calls and retry protocol failures, HTTP 429 and 5xx responses. A `Retry-After` header can delay the next attempt by at most 300 seconds. Requests identify themselves as `paywall-agent/<version> (+<repository URL>)`.

`init` and `import` report each fetched page to standard error. The progress line uses `X-WP-Total` and `X-WP-TotalPages` when available. The final summary stays on standard output.

Paywalled sites: when `WP_USER` and `WP_APP_PASSWORD` are set, requests use HTTP basic auth with a WordPress application password. Use the least-privileged account the paywall lets read full text.

`--max-posts N` selects the newest N posts by descending ID across the configured post types. It applies to full imports.

### Full rebuild

1. Write `data/archive.db.tmp`: insert stories, build the full-text index, extract links to the outlet's own stories and resolve them to post ids by URL (including the `?p=<id>` form), write `meta`.
2. Keep the current archive and report an error if the rebuild is empty or has at least 10% fewer stories. `--force` skips the old story count check and can replace a corrupt archive.
3. Replace `data/archive.db` atomically.

A full rebuild removes stories that were unpublished, since they no longer appear in the public list.

### Incremental pull

`paywall-agent import --incremental`, and in the service every `incremental_minutes`:

1. Pull by modification time with `modified_after=<high_water_modified minus 5 minutes>&orderby=modified&order=asc`. Also pull by publication time with `after=<covers_through minus 6 hours>&orderby=date&order=asc`. The six-hour overlap catches scheduled posts whose publication was delayed and whose modification time stayed the same. Merge the results by post ID.
2. Update the story, full-text entry and outbound links in one transaction, then resolve links to the updated URLs. If a different post owns the same canonical URL, delete the old row and its outbound links and resolve its inbound links again. The overlap can return posts the archive already has.
3. Update `high_water_modified`, `covers_through` and `story_count` in `meta`.

Incremental pulls cannot see unpublished stories, which simply vanish from the public endpoint; the daily full rebuild removes them. A withdrawn story can therefore stay in the archive for up to a day. Edits and added corrections update a post's modification time, so incremental pulls pick them up.

`modified_after` needs WordPress 5.7 or later. If the site rejects the filter or the first page contains a modification date more than one hour before the requested start, the service stops incremental pulls and logs the reason. The tolerance covers the fall-back hour of daylight saving time. Full rebuilds continue.

Only one import runs at a time, whether full or incremental, started by the service or from the command line. A file lock on `data/import.lock` enforces this, because a manual import while the service is running would otherwise race the service's own writes.

### Schedule in the service

`serve` runs incremental pulls and full rebuilds in one background thread. On startup, the service schedules the next rebuild from `full_rebuilt_at`, the time of the last successful full rebuild. It starts a rebuild immediately if that time is absent or overdue. Failed runs are logged and the current archive stays in use. The newsroom needs no separate scheduled jobs.

Some sites disable the posts endpoint or block it with a security plugin. The import reports the error if the endpoint blocks the request. Plugin content can still appear in the archive if its classes fall outside the filter.

## 6. Access modes

The example config defaults to subscribers mode. Newsrooms without a paywall can choose open mode.

- `open`: every caller gets full signed packages, with or without a token. Only the overall hourly cap applies. The repeated-message cache uses the fixed caller id `open`. The agent card declares no token requirement, and the card and replies drop wording that limits packages to subscribers. Known gap: one caller can use up the whole hourly budget; a per-caller cap is a later addition.
- `subscribers`: a caller without a valid token gets headlines and links only. Tokens are stored in `data/subscribers.json` as SHA-256 hashes. `paywall-agent token add`, `token revoke` and `token list` manage one token at a time. A revoked credential remains known for headline search and loses package access immediately. Known credentials use the configured per-caller and overall rates. Keyword-only requests share a separate budget at the same overall rate.

## 7. Signing key and trust

- `init` creates `data/signing-key` (base64 Ed25519 seed, file mode 0600) only when it does not exist, and prints the public key id. An existing key is left alone.
- `serve` refuses to start without a key and never creates one. On a disk that resets at restart, a new key at every start would break every caller that pinned the old one.
- The agent card lists the public key. The newsroom links to `agent_url` from its own website, which is how a caller confirms the agent belongs to the outlet.
- `paywall-agent verify pin <agent_url>` fetches the card and stores the service address, the key and the outlet’s site domain. It requires HTTPS outside `localhost`, `127.0.0.1` and `::1`. `paywall-agent verify check <package URL>` checks the signature, content ID and pinned domain. The story URL’s host must match the pinned site domain, with or without `www`. Use `--evidence` to also check live text and archived copies.
- The agent signs the SHA-256 of the model’s conversation window as a canonical JSON array of `{"role","text"}` objects. The window contains up to eight recent messages, including caller messages and outlet replies, through the latest caller message. The package records the count in `request.turns` and the ordered roles in `request.roles`. The verifier displays both fields and the hash. A no-match package requires the exact window via `--turns-file` or caller-only `--question` flags. A match package checks the supplied window when present. Rate-limited messages never enter the conversation.
- `ask --turns-file` records accepted exchanges and reuses the stored context and agent address on follow-ups. The recorder refuses to append if an explicit address or context conflicts with the recording, or if the agent returns a different context. `verify check --turns-file` finds the exact signed window in the recording and also accepts a JSON array that contains just that window.
- Back up `data/`. If the key is lost, callers must pin the outlet again.

## 8. Deployment

One long-running container (not scaled to zero, since the schedule runs in a background thread), one instance, with a persistent volume for `data/`. The repository ships a Dockerfile and a docker-compose example.

1. Get a server that can serve HTTPS and install Docker.
2. Put an OpenAI key in the environment.
3. Copy the example config and fill in the outlet and site details.
4. Run `docker compose run --rm agent init` to validate the config, create the key and import every post.
5. Run `docker compose up -d`, then link to the agent address from the outlet's website.

Platforms such as Cloud Run also work with one minimum and one maximum instance and a mounted volume; the README mentions this briefly.

## 9. Tests

Tests use a fictional outlet (Example Valley News on example.org) and no real stories.

Unit tests cover: config validation; `init` run twice keeps the key; `serve` refuses to start without a key; the importer against a local fake WordPress server (paging, backoff, both author sources, link resolution, refusing a sharp drop in story count); incremental pulls (new and edited posts, full-text sync, links resolved later, a repeated overlap window, incremental turning off on an old WordPress); the import lock blocking a second import; reopening after a full rebuild and not reopening after incremental writes; both access modes; token add and revoke; configured correction labels; bracketed words surviving the sentence split; verifier pin and domain check; and the existing signing, repeated-message and sources-line behavior.

End to end: `init` and `serve` against the fake WordPress server, a question through the bundled client, a package that verifies, and a one-byte tamper that fails.

## 10. Known limits

- Conversations and packages live in memory. A restart breaks earlier package links. Run one instance.
- Copies of linked documents are web archive snapshots nearest publication, not copies saved at publication.
- Subscribers mode is a token list with no membership system behind it.
- If the posts endpoint exposes only the lead author, the package names only that author. If the endpoint exposes no names, the byline is empty.
- OpenAI models only.
- Open mode has no per-caller cap.
- New and edited stories appear within 15 minutes. Withdrawn stories leave the archive within a day.
- Import on publish is not supported yet.
