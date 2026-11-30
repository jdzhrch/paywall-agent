# Paywall Agent

A subscriber benefit for the AI era: serve your paywalled stories to your paying subscribers’ AI assistants, with you in control.

Your newsroom installs and runs Paywall Agent itself. It puts an agent at your paywall: a program that answers on your newsroom’s behalf. Your paying subscribers’ AI assistants can ask it questions and get the exact sentences and sources from your stories. Everyone else gets headlines and links.

## Your subscribers’ AI assistants can’t read your paywalled stories today

A paying subscriber asks their AI assistant: “What did the local paper report about the new rent cap?” The story sits behind your paywall, so the assistant can’t read it. It pieces together reposts and summaries from other sites. Then it gives a figure you’ve since corrected. Your subscriber paid for your journalism and still can’t use it in the tool they use most. Your byline and your correction never reach them.

## With Paywall Agent, the assistant asks your newsroom and gets the exact sentences, sources and corrections

The same question now goes to your agent first. If it matches several stories, your agent asks which one the subscriber means. Then it sends back a signed source package: the exact sentences from your story, the documents each sentence cites with the web archive’s copy from around publication day, the author, dates, any correction and your usage terms. The assistant passes the sentences and sources on to your subscriber. Your subscriber reads your reporting, under your byline.

## Your newsroom gets four things

- **A subscription worth more.** Your paying subscribers can use your reporting inside their own AI assistants. That’s a real subscriber benefit.
- **You decide who gets what.** Subscribers get the exact sentences and sources. Everyone else gets headlines and links, and the links lead back to your paywall.
- **Your archive stays with you.** Your agent hands over only the few sentences each question needs, and each subscriber has an hourly limit. You don’t give your archive to any AI company.
- **Your byline, links and corrections travel with every sentence.** The signature lets anyone check that a sentence came from you and hasn’t been changed.

## Paywall Agent works in three steps

1. You install Paywall Agent on your own server. It imports every published story from WordPress, then picks up new and edited stories every 15 minutes.
2. You give each subscriber a credential. The subscriber hands it to their AI assistant.
3. The assistant asks in plain language. Your agent picks the exact sentences from your stories, signs them and sends them back. The assistant checks the signature before it quotes them to your subscriber.

## Newsrooms on WordPress that can run a server can use it today

You need three things:

- A WordPress site with WordPress’s built-in REST API turned on. If you have a paywall, you also need a WordPress application password for an account that can read full stories.
- A server with Docker.
- An OpenAI API key. You pay OpenAI for model use, by the question.

Paywall Agent has been tested end to end on the full archive of a real news site with more than 40,000 stories: import, questions, signing and verification. Two AI agents that had never seen it followed this README alone and deployed it from scratch.

For now, your newsroom issues and revokes subscriber credentials itself. The next step is to connect membership systems such as Newspack, Memberful and Piano, so a subscriber signs in once and their AI assistant is connected. Contributions are welcome.

Paywall Agent’s source code is public. News organizations may use and modify it for free, including for commercial purposes. You may not use it to provide a product that competes with it.

## Try it on your own computer

Install Docker Compose and set `OPENAI_API_KEY` in the environment where you run it. Use your computer as the server for this trial. Skip the HTTPS proxy and the link from your newsroom’s website.

```sh
git clone https://github.com/jdzhrch/paywall-agent && cd paywall-agent
cp paywall-agent.example.toml paywall-agent.toml
```

Fill in the outlet fields and WordPress REST address in `paywall-agent.toml`. Set `outlet.agent_url = "http://localhost:8080"` and keep `server.data_dir = "data"` and `server.port = 8080` with the supplied Compose file. Set `model.name` to an OpenAI model ID your key can use. If the model has no reasoning option, set `reasoning = ""` in `[model]`. For a paywalled site, set up WordPress application-password access before you import.

```sh
docker compose run --rm agent init
docker compose up -d
```

`init` creates the signing key once, prints its public ID and shows import progress. A large first import can take several minutes to about half an hour. Once the service starts, check that it responds.

```sh
curl http://localhost:8080/health
```

A healthy reply returns HTTP 200 and JSON with `"ok": true` and `archive_covers_through`, the latest publication time in the archive.

For a local installation without Docker, use Python 3.12 or later with SQLite 3.24.0 or later. SQLite must support WAL and FTS5 with the `unicode61` tokenizer and its `remove_diacritics 2` option. Run `python -m pip install .`, then `paywall-agent init` and `paywall-agent serve`. The CLI reads `--config` first, then `PAYWALL_AGENT_CONFIG`, then `./paywall-agent.toml`. Relative data paths start at the config file’s directory.

## Deploy on a server

1. Get a server with Docker Compose and an HTTPS reverse proxy. Give the agent its own public hostname.
2. Clone the repository, copy the example config and set `OPENAI_API_KEY` on the server as in the local setup. Set `outlet.agent_url` to the agent’s public HTTPS address. Replace `outlet.usage_terms` with your newsroom’s own terms before you go public.

   To list the model IDs your key can use for `model.name`, run this command. The default in `paywall-agent.example.toml` is the model the project used in testing.

   ```sh
   curl -s https://api.openai.com/v1/models -H "Authorization: Bearer $OPENAI_API_KEY" | python3 -c "import json,sys; print('\n'.join(sorted(m['id'] for m in json.load(sys.stdin)['data'])))"
   ```

3. Run `docker compose run --rm agent init` and `docker compose up -d`. Check `http://localhost:8080/health` from the server.
4. Point the HTTPS proxy at `127.0.0.1:8080` and link to `outlet.agent_url` from your newsroom’s website so callers can confirm the address.

Use one instance and keep it running. By default, the service checks for edits and newly published posts every 15 minutes and rebuilds the archive daily. A restart keeps the last successful rebuild time. If a rebuild is overdue, it starts immediately. For a managed container service such as Cloud Run, use one minimum and one maximum instance, a persistent volume that supports SQLite WAL and file locks, a fixed port and CPU that stays available between requests. Back up `data/` with the service stopped. Callers must pin the agent again if you lose its signing key.

## Connect WordPress

Set `wordpress.api_base` to the REST root, typically `https://news.example.org/wp-json`. The importer reads published posts from `/wp/v2/posts`. List any additional public REST post types in `wordpress.post_types`. It uses the rendered title, body, dates, canonical link and authors from the API. The correction and editor’s note labels in `[corrections]` should match the labels your newsroom uses.

Set `outlet.site_url` to the public host of the stories. A full rebuild stops if most story URLs use a different host. Incremental pulls can accept batches dominated by partner-site links. Packages use the last labelled correction, or the last labelled editor’s note if there is no correction. A same-host source link is a story only if it resolves in the archive. Links to uploads such as PDFs count as documents.

The importer takes the first source that supplies names, in this order. It checks named co-authors, Yoast’s article schema (including references to people in the same graph), Yoast’s plain author field, then WordPress’s embedded authors. It keeps the names in source order and removes duplicates.

`wordpress.strip_classes` removes elements that carry any of the listed classes, along with their contents, before the importer saves or indexes the body. The default list in the example config covers common Newspack, WordPress and Jetpack story lists and share widgets. A custom list replaces the default, and `[]` disables the filter. If an element on the strip list has no recoverable end, the importer discards the rest of the body, logs the post ID and counts it in the summary. Run a full import after a filter change. If startup reports an older archive schema, run `paywall-agent import` without `--incremental` before you serve it again.

For a paywalled site, create a [WordPress application password](https://make.wordpress.org/core/2020/11/05/application-passwords-integration-guide/) for the least-privileged account that can read the full text through the REST API. Put its username in `WP_USER` and the application password in `WP_APP_PASSWORD`. The importer sends them with HTTP Basic authentication over HTTPS. Check that the endpoint gives that account the full rendered body. Some paywall and security plugins need a REST API access rule of their own.

To refresh the archive manually, run `docker compose run --rm agent import --incremental`. The publication query looks back six hours from the newest archived story to catch delayed scheduled posts. The modification query has a five-minute overlap and tolerates a one-hour clock shift. If WordPress rejects or ignores the modification filter, the service reports the issue and continues full rebuilds. Omit `--incremental` for a full rebuild. Use `--force` to replace a corrupt archive or accept an empty result or a drop of at least 10%. Use `import --max-posts N` with a separate data directory to sample the newest posts by ID.

## Give subscribers access

The example config defaults to `subscribers` mode. An active token unlocks signed source packages. Callers with lapsed, revoked, unknown or absent tokens get up to three headlines and links.

Set the mode and hourly caps under `[access]`. In subscribers mode, known credentials share the overall cap and each subscriber has their own cap. Keyword-only callers share a separate budget at the same overall size.

These commands use the opaque subscriber ID `reader-42`.

```sh
docker compose run --rm agent token add reader-42
docker compose run --rm agent token list
docker compose run --rm agent token revoke reader-42
```

`token add` prints the credential once. Share it privately. The service stores only its hash. A revoked credential stops unlocking packages immediately. Reissue it with `token add` after revocation.

If your newsroom has no paywall, set `access.mode = "open"`. Anyone can get signed source packages without a token. The overall hourly cap still applies.

## For AI assistant developers

Create and activate a virtual environment, then install the CLI.

```sh
python3 -m venv .venv && . .venv/bin/activate
python -m pip install "git+https://github.com/jdzhrch/paywall-agent"
```

From a checkout, you can use `python -m pip install .` in the virtual environment.

Find the agent address on the newsroom’s website. Pin its public key, then use a fresh turns file for your first question. If the agent asks which vote you mean, answer with the same file. Copy the URL from the `Package:` line in the `ask` reply and use it in `verify check`.

```sh
paywall-agent verify pin https://agent.news.example.org
paywall-agent ask --agent-url https://agent.news.example.org --prompt-token --turns-file conversation.json \
  "What did the board decide about the school budget?"
paywall-agent ask --prompt-token --turns-file conversation.json "The April vote."
paywall-agent verify check 'https://agent.news.example.org/packages/sha256-<id>' \
  --prompt-token --turns-file conversation.json
```

The turns file saves the agent address, context ID and exact text on both sides. Use the same file and subscriber credentials for each follow-up. Omit `--prompt-token` in open mode. Scripts can pass `--token "$TOKEN"` to skip the prompt. Command arguments may appear in shell history and process lists, so load the token from a protected file or variable and clear it afterwards.

The verifier finds the signed message window in the file. For a single question, `--question` also works. Local testing can use `http://localhost`, `http://127.0.0.1` or `http://[::1]` with the service’s port. Other addresses require HTTPS.

Add `--evidence` to compare the live story text and source snapshots. Install `.[verify]` for PDF text checks. The [caller guide](docs/INTERFACE.md) describes verification, request and reply formats, and what to pass on with a quote.

## Known limits

- Conversations and packages live in memory. A restart breaks earlier package links. Run one instance.
- Copies of linked documents are web archive snapshots nearest publication, not copies saved at publication.
- Subscribers mode is a token list with no membership system behind it.
- If the posts endpoint exposes only the lead author, the package names only that author. If the endpoint exposes no names, the byline is empty.
- OpenAI models only.
- Open mode has no per-caller cap.
- New and edited stories appear within 15 minutes. Withdrawn stories leave the archive within a day.
- Import on publish is not supported yet.

## License

[PolyForm Shield License 1.0.0](LICENSE). Copyright 2026 Rongcheng Zhang.

You may use, change and share Paywall Agent for free for any purpose, including commercial use, except to provide a product that competes with Paywall Agent or with a product that the author builds on it. A changed version or a free offering can still compete. A newsroom that runs it for its own subscribers does not compete. For any other arrangement, email zhrchwork@gmail.com.
