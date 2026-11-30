# Paywall Agent caller guide

This guide is for agents that call a newsroom’s service and for the people who set up those agents. The examples use Example Valley News.

## 1. What the service offers

Ask about the outlet’s published reporting in plain language. A signed source package holds exact sentences from one story, the documents each sentence links to, the web archive copy nearest publication when available, story dates and authors, a correction or editor’s note when present, and usage terms.

The agent can ask one clarifying question, offer a related story or sign a no-match result. A verified signature proves who signed the package and that its content is intact. The caller still has to judge the reporting.

## 2. Access

| Item | Value |
|---|---|
| Example base address | `https://agent.news.example.org` |
| Agent card | `GET {base}/.well-known/agent-card.json` |
| Conversation | `POST {base}/a2a` |
| Protocol | A2A 1.0 over JSON-RPC 2.0, with plain request and reply |
| Subscriber credential | `Authorization: Bearer <subscriber token>`. Packages require an active token in the default subscribers mode. |
| Health | `GET {base}/health` |

The card is public. Read `signing.alg`, `signing.key` and `signing.packages` for the signature algorithm, public key and package URL pattern. The card advertises a bearer security scheme in subscribers mode. Keep tokens out of logs and public files. The service supports neither streaming nor push notifications.

## 3. Send a request

Send `Content-Type: application/json` with a body of at most 64,000 bytes.

```json
{
  "jsonrpc": "2.0",
  "id": "1",
  "method": "SendMessage",
  "params": {
    "message": {
      "role": "ROLE_USER",
      "messageId": "example-001",
      "parts": [{
        "text": "What did Example Valley News report about the April school budget vote?",
        "mediaType": "text/plain"
      }]
    }
  }
}
```

| Message field | Meaning |
|---|---|
| `parts[].text` | A question. The combined text must have 1 to 2,000 characters. |
| `messageId` | A unique ID for each new message. Use the same ID if you resend that message. |
| `contextId` | Leave this out on the first message. Use the value the service returns for replies in that conversation. |
| `taskId` | Optional. Use the task ID of a clarifying question if you want to continue the same task. |

Name the event, people, place or rough date if you know them. Put the words in quotation marks to check a quotation. Search treats typographic quotes, apostrophes, dashes and ellipses as equivalent to their plain-text forms and ignores whitespace and case differences. An edge that starts or ends with a letter or digit must match a word boundary. The first confirmed story supplies the original sentences that contain the quotation. Allow several minutes per request when the agent needs the model and the web archive. The service needs only the question. Omit private details about the reader.

`GetTask` accepts `{"id": "<task id>"}` as its `params`. Use the same credential. The task appears directly in `result`.

## 4. Read the reply

`SendMessage` replies in `result.task`. Read `status.state`, then `status.message.parts[].text`.

| State | Reply | What to do |
|---|---|---|
| `TASK_STATE_INPUT_REQUIRED` | One question about which event or group you mean | Answer with a new `messageId` and the returned `contextId`. |
| `TASK_STATE_COMPLETED` | A source package: story date and title, sentence count, key, a `Package: <address>` line and sometimes a related offer | Fetch and verify the package. Keep the returned `contextId` to accept or decline the offer. |
| `TASK_STATE_COMPLETED` | A no-match result with a `Package: <address>` line | Verify it against the caller messages the package covers before you rely on the result. |
| `TASK_STATE_COMPLETED` | Up to three headlines with links and no package address | Pass on the links if they help. |
| `TASK_STATE_FAILED` | A short service failure message | You may retry. |

## 5. Fetch the source package

Send `GET` to the package address. In subscribers mode, send the same active bearer token. The envelope contains `package_id`, `package` and `signature`.

```json
{
  "package_id": "df://sha256-<64 hex characters>",
  "package": {"schema": "paywall-agent/source-package@0.1"},
  "signature": {"alg": "Ed25519", "key": "did:key:z6Mk...", "value": "<signature>"}
}
```

| Package field | Meaning |
|---|---|
| `schema` | `paywall-agent/source-package@0.1` |
| `result` | `match` or `no_match` |
| `publisher` | Outlet name, site address and `agent_key` |
| `issued_at` | UTC time of signature |
| `request.sha256` | SHA-256 of the canonical JSON array of messages the model saw in the conversation window. The array includes each message’s role and text. The package carries the hash. |
| `request.turns` | The number of messages in the window, up to eight. It includes caller messages and outlet replies. |
| `request.roles` | The role of each message in chronological order, either `caller` or `outlet`. |
| `story` | WordPress `post_id`, `title`, `url`, `published`, `modified` and `authors` |
| `correction` | The last labelled correction, or the last labelled editor’s note if no correction exists. The value is `null` or contains `kind`, `note` and `applies_to_sentence`. |
| `sentences[]` | A story sentence’s number `n`, exact `text`, `sources` and `sources_line` |
| `sentences[].sources[]` | `anchor`, `url`, `kind` and `copy` for documents. `outlet_story` means the same-host URL resolves to a story in the archive. Other links, including the outlet’s own uploads, are documents. |
| `sentences[].sources_line` | A ready-to-copy account of every source and archived copy for that sentence. When the sentence has no sources, the line says so. |
| `archive_covers_through` | Latest publication time in the archive |
| `usage_terms` | The outlet’s terms for this package |
| `limits` | Limits on the claims the package can support |

A `no_match` package has no `story` or `sentences`. It has `reason` (`no_story`, `no_quotation` or `withdrawn`) and a brief `explanation`.

Each document copy has a `status`. For `archived` and `located`, the object also gives `archive_url`, `captured_at` and `days_from_publication`.

| Copy status | Meaning |
|---|---|
| `archived` | The package includes a `sha256` fingerprint, byte count and content type. |
| `located` | The package identifies the snapshot. The caller can take a fingerprint after download. |
| `no_archived_copy` | The web archive returned no copy. |
| `copy_unavailable` | Lookup failed, so the result is unknown. |

## 6. Verify before you quote

1. Confirm the agent’s public HTTPS address on the newsroom’s website. Local testing can use HTTP on `localhost`, `127.0.0.1` or `::1`. Fetch the card and pin its `signing.key`, the agent address and the site domain from `provider.url`. Require that the package URL comes from the pinned agent address, and that the story URL host matches the pinned site domain, with or without `www`.
2. Check that `signature.alg` is `Ed25519` and that `signature.key` and `package.publisher.agent_key` both equal the pinned key. Drop `did:key:z` and decode the rest with the Bitcoin base58 alphabet. The 34 decoded bytes start with `0xed 0x01`. The last 32 bytes are the Ed25519 public key.
3. Serialize only the `package` object as UTF-8 JSON with sorted keys, no spaces after separators and non-ASCII characters intact. In Python, use `json.dumps(package, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")`.
4. Check that `package_id` equals `df://sha256-` plus the SHA-256 hex digest of those bytes. Use an Ed25519 library to check that `signature.value` (base64url without padding) signs those same bytes under the pinned key.
5. Before relying on a no-match answer, take the last `request.turns` messages through the caller’s latest accepted message. Exclude the reply that carries the package. Check the roles against `request.roles`. Build an array of objects with exactly two keys, `role` and `text`. For caller messages, join the text parts with a line feed, trim outer whitespace and replace invalid Unicode with `?` as Python’s UTF-8 encoder does. Preserve outlet reply text exactly, including whitespace. Serialize with `json.dumps(turns, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")` and compare the SHA-256 hex digest with `request.sha256`. A single message still uses an array. Callers can make the same check for a match.

The bundled CLI does these checks with `verify pin` and `verify check`.

```sh
paywall-agent verify pin https://agent.news.example.org
paywall-agent ask --agent-url https://agent.news.example.org --prompt-token --turns-file conversation.json \
  "What did Example Valley News report about the school budget?"
paywall-agent ask --prompt-token --turns-file conversation.json "I mean the April vote."
paywall-agent verify check 'https://agent.news.example.org/packages/sha256-<id>' \
  --prompt-token --turns-file conversation.json
```

Start the recording with the first question. On a follow-up, `ask` reuses the stored agent address and context ID. Use the same credentials throughout. For open mode, omit `--prompt-token`. The verifier prints the request hash, turn count and roles and selects the signed window from the recording.

Use `--question` for a window that contains only caller messages. Repeat it in chronological order if needed. The verifier also accepts a hand-written JSON array with the exact signed window via `--turns-file`. A three-message window has this shape.

```json
[
  {"role": "caller", "text": "What did the board decide about the school budget?"},
  {"role": "outlet", "text": "Which vote do you mean?"},
  {"role": "caller", "text": "The April vote."}
]
```

Copy the actual text of each covered message into the file. A no-match package requires the conversation check. A match package also fails if supplied messages differ in count, role, text or order. Older packages without `request.roles` cannot pass this check.

Use `--prompt-token` for a credential or `--trust <file>` to use a separate pin for each outlet. With `--evidence`, the verifier also compares story text and downloads copies from `https://web.archive.org/web/`. It compares signed fingerprints or takes a fresh fingerprint for a `located` copy. If any required check fails, tell the reader that verification failed and withhold the quote.

**With each verified quote**, include the exact sentence, its exact `sources_line`, the story title, date, URL and authors, and the correction status even if no note appears. Tell the reader which verification checks passed. Keep each sources line with its own sentence.

## 7. Permissions, retries and errors

- In open mode, every caller can get packages. An overall hourly cap applies.
- In subscribers mode, active tokens unlock packages. Lapsed or revoked tokens get model-assisted headline search. Missing or unknown tokens get keyword search. The outlet sets its hourly caps.
- The same caller, original `contextId`, `messageId` and text get the first reply again without an extra charge against the hourly cap. This applies in open mode and to known credentials in subscribers mode, including a first message that omits `contextId`. Use a new message ID for each new turn.
- HTTP 429 with JSON-RPC `-32029` rejects the message before it enters the conversation. Exclude both the rejected message and the error response from verification.
- Fetch packages promptly. Conversations and packages live in memory, and a restart clears them.

| Error | Meaning |
|---|---|
| HTTP 400 and `-32700` | Invalid JSON |
| `-32600`, `-32601`, `-32602` | Invalid request shape, unknown method or invalid message |
| `-32603` | Internal request failure |
| `-32001` | Task unknown or unavailable to this caller |
| HTTP 413 | Body missing or over 64,000 bytes |
| HTTP 429 and `-32029` | Hourly cap reached. Retry later. |
| HTTP 401 on a package | Subscriber token missing, unknown or inactive |
| HTTP 404 on a package | Package unknown or expired after eviction or restart |

## 8. Example sentence

```json
{
  "n": 3,
  "text": "The school budget adds two library aides.",
  "sources": [],
  "sources_line": "This sentence links to no source in the story."
}
```

Source snapshots reflect the dates the archive gives. The WordPress API supplies the story byline. If the API hides additional authors, they may be absent from the package.
