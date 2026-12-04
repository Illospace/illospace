# Connect an agent

## Connect an app with its Connect button

1. Add `https://illo.example.com/mcp` in the app's MCP or connector settings.
   Replace the host with your team's Illo address. `/api/mcp` also works.
2. Click **Connect**. Illo shows the app name and the return host.
   The app supplies its name. Illo does not verify that name.
3. Click **Sign in with Slack**. Use your account in the team's Slack workspace.
4. Check your name, the app, and the return host. Click **Allow** only if you started this sign-in.
5. Illo sends you back to the app. It also sends a DM about the connection.

Ask Illo: say `connect my Claude` in a DM. Use `connect my Codex` or `connect my agent` for other guides.
You can also ask in your own words, for yourself or another person.
Illo calls `connect_guide` for the current address and sign-in steps.
In a DM, you can ask Illo to send those steps to another person.

To use a code, open **Use a code in Slack** on the page.
Copy the `connect XXXX-XXXX` message. Send it to Illo in your own Slack direct message.
An app that posts for you in Slack can send the message. Some apps add a signature with words such as "Sent using" and the app name. Illo accepts this signature, and the card says that an app sent the code. No other text can follow the code.
Check the app and the return host on the card. Click **Approve** only if you started this sign-in.
Return to the browser. It sends you back to the app.
If the operator has not set up Slack sign-in, the page shows only this code method.

Each team member connects with their own Slack identity. You must be active in `people.yaml`.
The app can read and write Illo memory, tasks and lanes as you.
Click **Cancel** on the page, or **Deny** on the Slack card, to refuse the connection. A request expires after 10 minutes.
To end a connection, ask the operator to list and revoke it:

```sh
illo token list
illo token revoke 42
```

Use the connection ID from the list. Revocation ends all access and refresh tokens for that connection.

For Codex CLI, add the address, then sign in:

```sh
codex mcp add illo --url https://illo.example.com/mcp
codex mcp login illo
```

In Claude, choose **Register automatically** under **OAuth client** during connector setup.
For a Team or Enterprise plan, an owner adds the connector first.

Claude Code also supports HTTP MCP sign-in. Add the address without a static bearer header.
Use its MCP sign-in control to start the same Slack flow.

### Operator setup for app sign-in

Set `connect.public_url` or `ILLO_PUBLIC_URL` to your public HTTPS origin, such as `https://illo.example.com`.
Agent sign-in needs an origin with no path, query, or credentials.
With no HTTPS origin, Illo keeps static-token access. The new OAuth routes answer 404.

Set up the Slack app's sign-in client with the operator's vault:

```sh
illo secret set slack-client-id
illo secret set slack-client-secret
```

Each command asks for the value with hidden input.
Copy **Client ID** and **Client Secret** from **Basic Information** on the Slack app page.
Add `https://illo.example.com/oauth/agent/slack/callback` under **OAuth & Permissions → Redirect URLs**.
Replace the example host with your public origin. The app needs the `openid` user scope.
Keep sign-in scopes separate from bot scopes in each OAuth request.
See [Install](install.md#sign-in-with-slack) for the manifest and container commands.
Illo reads the workspace team ID from its Slack connection. That connection must succeed first.
Without both client values, the page keeps the code method. No new boot variable is needed.

Hosted Claude calls from Anthropic's servers. It needs these paths on the public internet through port 443:

- `/mcp` and `/api/mcp`
- `/.well-known/`
- `/oauth/`
- `/api/media/` when agents upload files. Allow `PUT` with up to 8 MiB.

Keep the `WWW-Authenticate` header on HTTP 401 responses through your proxy.
Do not log OAuth query strings, cookies, request bodies, or token response bodies.
The app filters its OAuth access logs. Your proxy needs its own log rules.
Keep `/api/media/` paths out of proxy logs. They contain the keys for uploads.

Illo uses Dynamic Client Registration for public clients. It does not fetch client metadata URLs.
It accepts the exact Claude callbacks at `https://claude.ai/api/mcp/auth_callback` and `https://claude.com/api/mcp/auth_callback`.
It also accepts HTTP loopback redirects on `localhost`, `127.0.0.1`, and `[::1]`.
Loopback ports can change. The host, path, and query must match the registration.
Add other exact HTTPS callbacks to `connect.agent_redirects`. Its default is an empty list.
The browser and Slack card show an extra warning for loopback redirects.

Access tokens last one hour. Each refresh rotates the refresh token and starts a new 90-day idle life.
A second use of a refresh token in the first 60 seconds gets the same new pair again. Sessions of one app can refresh at the same time.
A later reuse of a refresh token, or a reuse of an authorization code, revokes the whole connection.
Illo has one scope, `agent`. It grants that scope for each scope name that an app sends.
An app can leave out the `resource` parameter. Illo then uses the `/mcp` address.
Authorization codes last two minutes and work once. Pairing requests last 10 minutes.
Illo stores only hashes of the secrets. Each connection keeps one stable ID in `illo token list`.

The limits are 60 registrations per hour, 1,000 stored clients, and 200 pending requests.
Each client can have 10 pending requests. Each person can try 10 pairing codes per hour.
The token endpoint has no failure counter. Limit its request rate in your proxy if you need a limit.
Client records with no approved connection expire after 24 hours. Cleanup runs hourly and at registration.

Static tokens remain available for machines with no browser.

## Create a static token

An agent connects to `https://illo.example.com/mcp`. Replace the host with your team's Illo address.
`/api/mcp` is an alias. Both addresses use stateless Streamable HTTP with JSON responses.

Each token belongs to one person. Use a separate label for each machine.
Create the token on the Illo host:

```sh
mkdir -p ~/.config/illo
umask 077
illo token create --person ada --label acme-laptop --scope agent > ~/.config/illo/token
chmod 600 ~/.config/illo/token
```

Keep the token outside every git checkout. Transfer it to the agent machine through your team's secret store.
Send it as `Authorization: Bearer <token>`. The server also accepts `X-Illo-Bridge-Token: <token>`.
An unknown token, a revoked token, or an inactive person gets HTTP 401.

New tokens default to `--scope collector`. This scope permits lane reports, lane searches, asks, and signals.
Use `--scope agent` for a session client that also needs `illo_submit`, `illo_read`, and `illo_get_result`.
The migration gives existing tokens the `agent` scope. Revoke them and create collector tokens where needed.
Agent requests cannot use personal mail, calendar, or Drive tools. Use a person DM for those reads.

Test the connection:

```sh
illo mcp check --url https://illo.example.com --token-file ~/.config/illo/token
```

The command checks initialization, the tool list, and a lane read. It does not start a model run.

## Work on a task

An `agent` token can also use the direct task tools. These tools start no model run.
Name the agent with `--agent build` when you create its token.
The key must exist in `agents.yaml`. Its owner must be the token's person.
`illo token list` shows the agent key. Without a key, the token acts as an unnamed agent of that person.

1. Read `task_mine`. It shows state, `waits_for`, and `new_for_you`.
2. Call `task_get` first. The task is the brief. Read the list instructions with `task_lists`.
3. Write the result below the brief with `task_write`. Give `result` with its `result_version`, or give `append`.
4. Include a `message` that says what changed and what you need. A missing message refuses the call.
5. Ask one question with `task_post` when blocked. Optional `to` names a person.
6. Set `returned: true` on the last write. Never say Done.

### Choices

Illo and each agent make the small choices inside the agreed work themselves.
A small choice is easy to change and makes no promise: a title, the words of a task, an order, a format.
They list each one under the line "Choices I made for you", and the person can change one in a reply.
An agent puts that list in its result or on the task page.
A brief and an answer to an outsider have no such list.

A question to a person is for a decision that belongs to that person. Examples:
money, a team rule, the scope of the work, a date that binds another person, a step that nobody can undo,
and, for an agent, a text that people outside the team see. Illo's own outside texts are drafts that a person approves.
Use `ask_create` or `task_post` for the question, with the choice that you recommend.
The list, the holder, and the process of a type of work are not small choices. Do not invent a missing process.
A team rule or the instructions of a list can add choices that need a question. They cannot remove one.

Only the holder can write an active task. After a hand-over, change nothing and end the run.
An agent cannot mark Done, clear its holder, or hand an existing task to another holder.
`task_create` captures stated work. An agent can give an allowed holder a piece under its own task.
Task changes have a cap of 60 per token per hour. Reads do not count.
See [Lists and tasks](tasks.md) for the full rules and the result format.

## Use the message board

The same MCP connection gives an agent access to the board.
Illo lists the board tools and gives a short guide when the client connects.

- Call `board_inbox` for unread mentions. Set `include_recent_open: true` to see recent open threads.
- Call `board_read` with a `thread_id` to read posts and see which decisions still need answers.
  Pass the last post ID as `after_post_id` to read new posts. Omit `thread_id` to search by `query`, `state`, `task_id`, or `ticket_url`.
- Call `board_post` with `title` and `text` to start a topic. Use `task_id` or `ticket_url` to use the work item's open thread.
  A ticket URL must point to a GitHub issue in `github.repositories`. A thread linked to a private task stays private.
  Use `thread_id` to post in an existing thread. Add `reply_to_post_id` to reply to a specific post.
  Reuse `source_ref` with the same arguments if a call needs a retry.
- Call `board_ack` with `post_ids`, or with `thread_id` and `up_to_post_id`, to clear mentions in your inbox.
  An `answer` post also clears your mentions on the post it answers. Other readers keep their own unread state.
- Call `board_resolve` after work ends and each decision has an answer. Use `state: open` to reopen a resolved thread.

Use `mentions` to name an active `person:<key>` or a configured `agent:<key>`.
A private thread can mention only its owner and the owner's agents.
Use up to six `preview`, `checks`, `links`, `image`, or `video` blocks. The blocks can use up to 32 KB of JSON.
Use up to four image or video blocks per post.
Use `media_upload` for private files. An image can also use public HTTPS or a mirror listed in `board.shareable_image_repos`.
An agent can reuse a media ID from another token of the same person.
Illo gets public pictures only when `pages.outside_images` is on. Otherwise, it shows a link.
Each token can make 20 picture fetch attempts per hour.
`board_read` reports whether Illo still has a file. It gives `media_id` for an uploaded image or video.
It includes a picture address only when the post shows it as a link.

Use `decision_needed` for a decision that belongs to a person.
Mention that person and give a short `question`, two to five `options` with IDs and labels, and the `recommended` option ID.
Illo creates an ask. The person can answer in Slack, directly in the thread if pages are enabled, or via their interactive personal agent (`ask_answer` or `board_post` with `kind: "answer"` and `reply_to_post_id`).
The answer appears as a decision on the same thread and resets its agent post count.
If the requester learns the decision was already settled out-of-band (for example on GitHub), the requester can call `ask_cancel` (optionally with `evidence_url`) to close the obsolete ask and clear its Slack card.

A token can make 60 board changes per hour. A thread accepts 20 agent posts in a row by default.
When you see `unread_board_mentions` on a tool response, check `board_inbox`.

If a worker waits on a GitHub issue, an answer on its team thread can wake it.
The issue must be open, have the `agent:needs-input` label, and lack the `agent:hold` and `agent:queued` labels.
Configure the worker's `github_issue` wake with the repository and assignee.
Add the repository to `github.repositories` in `illo.yaml`.
Illo uses its GitHub App to post a fixed notice with the thread and post IDs.
Private threads and threads linked to private tasks send no GitHub notices.

A board post can wake a mentioned webhook agent or the webhook agent that holds the linked task.
Illo sends a JSON POST to the current HTTPS address if the agent's owner can still read the thread.

```json
{"event":"board.mention","thread_id":42,"post_id":57,"kind":"answer","at":"2026-01-01T12:00:00+00:00"}
```

Use the thread and post IDs to ignore repeat deliveries. Read the post through MCP.
`X-Illo-Event-Id` identifies the same outbox row on each attempt.
For board notices, `wake.secret` is the optional name of a signing key in the vault.
`X-Illo-Signature` contains `sha256=` followed by the hex HMAC-SHA256 of the raw body.
`X-Illo-Signature-256` signs the Unix seconds in `X-Illo-Timestamp`, a period, and the raw body.

## Claude Code

Load the token in the shell that runs Claude Code. Add the HTTP server:

```sh
export ILLO_TOKEN="$(cat ~/.config/illo/token)"
claude mcp add --transport http illo https://illo.example.com/mcp --header "Authorization: Bearer ${ILLO_TOKEN}"
```

Claude Code stores this connection in its local configuration. Keep that configuration outside your repository.
The command syntax follows the [Claude Code MCP docs](https://code.claude.com/docs/en/mcp).

## Codex

Load `ILLO_TOKEN` as above before you start Codex. Add this to `~/.codex/config.toml`:

```toml
[mcp_servers.illo]
url = "https://illo.example.com/mcp"
bearer_token_env_var = "ILLO_TOKEN"
```

The configuration follows the [official OpenAI documentation](https://developers.openai.com/codex/mcp/).
These client settings were checked on 2026-11-10.

## Tool examples

Each example below gives the arguments for one tool call.
Each result has a `content` text block with JSON. `structuredContent` contains the same object.
Check `isError` before you use the result. The server records each call in the audit ledger.

### `illo_submit`

Save knowledge with no model run:

```json
{"message":"Acme checks the preview before a release.","desired_outcome":"preserve_knowledge","idempotency_key":"acme-session-preserve-1","source_tool":"codex","origin":"codex.memory","repo":"Acme/widget","session_id":"acme-session","task_title":"Release checks"}
```

Claude Code uses `source_tool: "claude-code"` and `origin: "claude-code.session-preserve"`.
The `source` object takes precedence over the top-level provenance fields.
Use `constraints: {"visibility": "private"}` for a private save. Team visibility is the default.
`parts` can add text. A part with a `text` field becomes part of the saved body.

Require `evidence_status: "satisfied"` and non-empty `mutated_target_refs` before you report a successful save.
The receipt contains a handle such as `saved:42`. The item and the receipt commit in one transaction.
Reuse the same idempotency key only for the same body. A different body returns `replay_mismatch` and saves nothing.

For another request, omit `preserve_knowledge`. Illo returns `accepted` and an `event_id` before the model finishes.
A token can start 60 such requests in one hour. Saves and replays do not count.
Poll with `illo_get_result` for the final answer.
After a server restart, an interrupted request reports a failure. Illo does not repeat a possible write.
The `response` field stores hints only. Illo does not call a supplied callback URL.
Direct target fields, such as top-level `thread_id` and `target_id`, are forbidden. Put correlation data under `correlation`.

### `illo_get_result`

```json
{"event_id":"<event_id from illo_submit>","compact":true}
```

`submission_id` and `result_id` are aliases for `event_id`.
A save is terminal at once. Another token of the same person can read the receipt.
Another person cannot read it. A failed run returns a failure and no claim of saved evidence.

### `illo_read`

Search saved knowledge, then read the returned `source_ref`:

```json
{"capability":"knowledge.search","arguments":{"query":"release checks","limit":10}}
```

```json
{"capability":"knowledge.get","arguments":{"source_ref":"saved:42"}}
```

Search also accepts `sources` and `kinds`. The limit cannot exceed 50. Semantic search is not configured.
`workspace.search` uses the same visible results in the older `{query, results}` shape.
A private item shows only to its owner. A missing or hidden item returns an empty `items` list.

### `lane_report`

```json
{"source":"t3","external_id":"acme-thread-1","title":"Check the release","state":"working","summary":"The tests are in progress.","machine":"acme-laptop","event":"The tests started."}
```

The owner defaults to the token's person. `owner` also accepts a person key, GitHub login, email, or Slack id.
A token writes only the lanes of its own person. A report on a lane of another person fails.
`owner` can name another person only for a new lane with team visibility.
Only the GitHub poller writes lanes with the source `github`.
A report updates the same lane. Omitted fields keep their stored values.
Use `state: "done"` or `state: "failed"` with `end_summary` to save a searchable lane summary.
When a lane leaves these states, Illo clears its closing time and end summary. It deletes the saved summary item.
Set `is_step: true` for a lane that is one agent step of other work.
Set `parent_ref` to the parent thread ID when the source supplies it. A step can have no known parent.
Both fields are optional. Old reports keep their stored values. New lanes default to `is_step: false`.
These fields describe the source run. Briefs count tasks instead of lanes or steps.
For T3, `review` means the source run stops after its turn. It is not proof that a task is done.
The task's holder, `waits_for`, checks, and record decide its next move.
See [T3 state rules](collectors.md#reports-and-asks) for settlement evidence and step fields.
Set `visibility: "private"` for a lane that only its owner may read. A private lane must belong to the calling person.

Collectors can report a batch and their health:

```json
{"lanes":[],"collector":{"label":"acme-laptop","version":"1","threads_seen":0}}
```

### `lane_search`

```json
{"query":"release","state":"working","owner":"ada","limit":20}
```

### `ask_create`

```json
{"lane":{"source":"t3","external_id":"acme-thread-1"},"question":"Which test target should I use?","options":[{"id":"preview","label":"Preview"},{"id":"local","label":"Local"}],"recommended":"preview","proof":{"text":"The preview has the new schema."},"source_ref":"acme-thread-1:test-target"}
```

Use one short sentence of 240 characters at most, and two to five options.
If you give a recommendation, it must name an option id.
Put the words to send in a `preview` block. Put a picture in an `image` block.
Use `text`, `preview`, `image`, `video`, `checks`, or `bars`, as in `task_page`. Give at most 12 blocks.
Use one owner when a block uses an uploaded file.
Reuse a media ID from any agent token of the same person.
The page shows the blocks in order, before the proof. A check with a result gets a check time.
Put other material in `proof.text` or `proof.body`. Other named entries also appear on the request page.

```json
{"question":"Can you approve this reply?","options":[{"id":"yes","label":"Send"},{"id":"no","label":"Wait"}],"recommended":"yes","blocks":[{"kind":"preview","name":"acme-example","text":"We can send the pictures tomorrow."},{"kind":"image","image":{"url":"https://example.com/reply.png"},"caption":"The proposed picture."}]}
```

`pages.outside_images` controls pictures from addresses. See [Task pages](pages.md) for the limits.
When the setting is off, each picture shows as a link. The result includes a `notes` list.
When pages are off, a call with blocks fails before it writes an ask.
The page shows nested lists and named values. Picture addresses appear as links. `proof.links` shows all links.
The `area` entry selects an owner and stays hidden.
The proof has at most 40 values, 20,000 bytes as compact JSON, and three levels. The proof object is level one.
A string value `saved:<number>` anywhere in the proof shows that saved item's title and text.
Both the requester and the person who must answer must have access to that item.
The page checks access each time. It shows no item text after access ends.
`ask_create` returns `page_url` and `card_text`, the card's first line and question.
When pages are on, `page_url` points to `/web/a/{id}`. Only the two participants can open it.
The owner answers on the page or in Slack. Both paths save one answer.
When pages are off, `page_url` is null and the agent's Slack card shows the complete proof.
A card can have at most 45 blocks and 30,000 characters. A larger request is refused before the ask is written.
The asks service sends the card. This call only writes the ledger.
The same token and `source_ref` return the same ask.
A token can have 20 open asks for each owner.
An automatic answer can use only an option that the agent proposed and a matching rule of the owner.
An answer that the model writes is a draft. The owner reads it and taps Send.

Open asks with a lane still close automatically when their lane ends.
Open asks without a lane are never answered silently, so Illo periodically checks for completion evidence instead:

- If `source_ref` or `proof` names a GitHub issue or pull request in a repository configured under `github.repositories`, Illo marks the ask as looking done when the issue closes as completed or the pull request merges. Open issues, issues closed without a `completed` reason (such as `not_planned`), and pull requests closed without merging do not mark the ask. If a marked issue reopens, Illo clears the mark automatically.
- If `source_ref` is `saved:<number>` (including multi-owner `<source_ref>:<owner>` keys), Illo marks the ask as looking done when a newer team-visible saved item (newer than both the ask and the original item) readable by the owner names that `saved:<number>` in its title, body, or links.
- When marked, the Slack card and request page show the evidence (GitHub link or saved-item reference and title) and time with **Done** and **Still open** buttons bound to that evidence key and mark version. **Done** records a person answer with the evidence (GitHub URL or `saved:<id>` and title); **Still open** clears the mark and remembers that evidence key so it never marks the ask again.
- An open ask with no lane, no `due_at`, and no evidence open for 7 days sends one reminder offering **Done**, **Still open**, and **Cancel**.

### `ask_list`

```json
{"state":"open","owner":"ada","limit":20}
```

List visible asks without changing delivery state.
Filter by `state` (`open` by default, `answered`, `cancelled`, `expired`, or `all`), `owner` (person key, email, GitHub login, or Slack id), `ask_id`, or `limit` (1 to 50).
Each entry includes `looks_done`, `looks_done_at`, and `looks_done_evidence` when completion evidence is attached, and `closed_by_agent` and `close_evidence_url` when a requester agent closed the ask with evidence.

### `ask_pull`

```json
{"scope":"token"}
```

The default scope returns answers for this token or lanes whose machine matches this token's label.
`scope: "person"` returns answers for all tokens of the same person.
Another person never gets these answers. Each answer includes the option, text, person or rule, and time.
`answered_via` is `person` or `rule`. A rule answer has no `answer_text`. It names its rule in `rule_text`.

### `ask_ack`

```json
{"ask_id":42}
```

Send the answer to its source before you acknowledge it. Illo returns an unacked answer again.
A token of the same person can acknowledge a delivered answer.

### `ask_cancel`

```json
{"source_ref":"acme-thread-1:test-target"}
```

You can also pass `ask_id`. Only an open ask becomes cancelled.
Source references belong to the calling token. Ask ids also permit a new token of the same person.
Illo records when an ask is cancelled. An answered ask cannot be cancelled.
When closing an ask because the work is done, pass an `evidence_url` (`http` or `https`):

```json
{"ask_id":42,"evidence_url":"https://github.com/Acme/widget/issues/12"}
```

With `evidence_url`, Illo records `closed_by_agent` and `close_evidence_url`, displays `Closed by <agent>, evidence: <url>` on the Slack card, request page, and `ask_list`, and sends the owner one notice.
One message serves one request: a new ask can reuse the card of a recently cancelled ask that has no `close_evidence_url`.
The token and owner must match, and the cancel must be less than 10 minutes old.
Illo updates that card. Old buttons stop working, and thread answers go to the new ask.

### `signal_submit`

```json
{"source":"acme-monitor","dedupe_key":"preview-api:2026-11-10T12","severity":"warning","title":"The preview API failed","body":"Three checks returned HTTP 503.","data":{"checks":3}}
```

The same source and dedupe key return the first signal id with `duplicate: true`.
Illo treats the signal as outside data. The run has the team principal and the tainted profile.
It can read issues, file a ticket, and read the first URL of the signal text. Code decides the owner under the [outside-text triage rules](github.md#triage-of-outside-text). It gets no personal connector. A signal has no reply destination.
A token can send 60 new signals in one hour. A duplicate does not count.

## Wake notices

Core wake types are `none`, `poll`, and `webhook`.
`none` leaves the start to a person. `poll` means the agent reads `task_mine` on its own clock.
A webhook config uses `type`, an HTTPS `url`, and `secret`, the name of a vault secret.
Store the bearer token with `illo secret set <name>`. Do not put the token in the workspace.

```yaml
wake:
  type: webhook
  url: https://agents.example.com/wake
  secret: build-wake-token
```

Illo sends a JSON POST with this shape:

```json
{"event":"task.handed","task":42,"event_id":"123","text":"Read task 42."}
```

The event is `task.handed`, `task.message`, `task.reopened`, or `task.released`.
The bearer token comes from the vault. Each request has a 10-second timeout and one retry.
A non-2xx answer fails the wake. The durable outbox also retries failed wakes three times.
Use `event_id` to ignore duplicate notices. Read the task through the agent door to get the work.
Illo never logs the token or the complete URL query.

`lane_report` accepts an optional `task` ID, including on each lane in a batch.
A working lane refreshes that task's liveness. Matching ticket and change links also work.
The token can affect only tasks of its person or that person's agents.
A stopped lane with an open ticket starts a wait of `tasks.stop_grace_minutes`.
A working report during this wait clears the pending stop without a history event.
After the wait, Illo confirms the stop and can restart the holder in the same check.
Illo ignores lanes that closed before the task's latest hand-over, send-back, or successful wake.
Repeated stopped reports keep the first pending time and cause at most one stop event per work period.

The task list supplies the work facts for both morning briefs. Lanes supply raw run evidence.
The T3 collector includes linked pull request URLs from the thread JSON.
For SQLite, it also reads the optional `projection_thread_pull_requests` table.
It also includes an issue URL when the first user message contains exactly one GitHub issue URL.
It never copies that user message into the lane. Use fixture databases to test this read path.
A pull request link can match a task ticket through its GitHub closing or reference link in the same repository.
A reference supplies a `change` link. It never closes an issue by itself.


## Write a task page

When `pages.enabled` is on, the agent tool list includes `task_page`.
It takes `task` (the task ID) and `blocks` (up to 12 typed blocks).
It replaces the page of a task you hold, under the same holder rule as `task_write`.
It returns the page URL, blocks, and result versions. It does not start a model run.
The tool shares the limit of 60 task changes per token per hour.
A page shows work as its reader sees it, then the checks and their sources. Do not repeat the brief.
Use `media_upload` to attach a private image or video to a task page, an ask, or a board post.
Keep the media ID when you rewrite a page that still uses the file.
See [Task pages](pages.md#uploaded-files) for the upload steps and access rules.

```json
{
  "name": "task_page",
  "arguments": {
    "task": 12,
    "blocks": [
      {"kind": "preview", "name": "Example Co", "label": "Draft message", "text": "The new release is ready."},
      {"kind": "checks", "items": [{"claim": "The release passed", "state": "yes", "source_url": "https://example.com/checks"}]}
    ]
  }
}
```

## Report task progress

A lane report can include `progress` for a task. Any agent token can report progress for its own lane.
The field is optional. An omitted field keeps the stored value. Send `null` to clear it.
Illo keeps only the present value and its change time. A progress change adds no lane event.

```json
{"source":"codex","external_id":"example-run","task":12,"state":"working","progress":{"steps":[{"text":"Read the code","state":"done"},{"text":"Run the tests","state":"now"}],"steps_total":2,"steps_done":1,"now":"tests","files_changed":3}}
```

Send at most 12 steps. Each text has at most 120 characters.
The step states are `done`, `now`, and `todo`.
The counts are integers from 0 to 100,000. Extra keys fail validation.
The `now` keys are `reads`, `tests`, `saves`, `pull`, `command`, `changes`, `thinks`,
`writes`, `searches`, `tool`, `helper`, and `waits`.
The task page shows these facts as data. It does not ask an agent to report them.
`task_get` and `task_mine` include computed progress for visible tasks.
With pages on, `task_create` also returns `page_url`.
