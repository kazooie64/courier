# Courier v0.4.0

Send a message or a work order between two existing Claude Code and Codex sessions on Windows. Courier chooses the delivery path, waits for one linked reply and returns it to the sender. No chat window, permanent daemon or Python dependencies are needed.

**Live exchanges count toward the usage limits of each Claude or ChatGPT account they contact.**

## New in v0.4.0

[Department handoffs](HANDOFF.md) add private name and alias routing, local text and binary copies, shared folder references and linked delivery receipts. A separate process verifies destination byte counts and SHA-256. A queued message still needs a matching receipt.

For this CLI, use the source checkout. The original v0.4.0 ZIP predates the new send flags. Keep `courier.py`, `text_attachment.py`, `verified_copy.py`, `local_routes.py`, `async_delivery.py`, `chat_selection.py`, `title_selection.py`, `dispatch_attempt.py`, `code_order.py` and `handoff.py` together in this development checkout. Existing route files still work. Configure the private directory separately before using `python -B handoff.py inventory`.

## Reach a working Claude chat

On Windows, the active inbox queues text from Claude or Codex on the same machine. A Claude Code hook offers it to the named chat after a tool finishes or when the turn ends. The conversation can stay busy. Courier never starts a competing writer. A long tool call, approval prompt or inactive hook can delay delivery. A closed receiver needs to reopen.

First install the current skills as described below. To opt in for all Claude Code projects, run these commands in PowerShell. Review any Claude Code prompts for the settings change. An existing session may need to reload its hooks.

```powershell
$scripts = "$HOME/.claude/skills/courier/scripts"
python -I -B "$scripts/push_hooks.py" enable
python -I -B "$scripts/push_hooks.py" check
```

The helper backs up an existing settings file and adds two [Claude Code hooks](https://code.claude.com/docs/en/hooks) to user settings. Each hook starts local Python, checks for mail addressed to that session and exits silently if it finds none. Stop feedback can continue a turn and use subscription capacity. Use `remove` in place of `enable` to unregister just these hooks. The check verifies configuration on disk. A linked receipt proves the agent saw the message.

**Optional wake for open, idle chats.** On Claude Code versions supporting [asyncRewake](https://code.claude.com/docs/en/hooks), use `enable-wake` to install the two hooks plus a background Stop hook. This can start a turn and consume subscription usage while you are away. Use `check-wake` to verify the settings and `remove-wake` to turn off just the background hook. The listener starts at a turn end after activation. A chat already sitting idle needs a turn to start listening. It waits for just under 24 hours in the same session. If the listener has ended or never started, mail stays queued for the next eligible event until expiry. The hook reports a message as context rather than typing into your chat. Only a linked acknowledgment confirms receipt.

From the sender's own chat and project, preview an authorized message. Use `--from claude` with the host's current session value for a Claude sender. When narrowing a search, use `--project` with the absolute storage project. A closed relocated chat requires that scope.

```powershell
$inbox = "$HOME/.agents/skills/courier/scripts/active_inbox.py"
$draft = python -I -B $inbox --preview --from codex --title "Release Desk" --message "Which checks remain?" | ConvertFrom-Json
$draft
```

Verify the exact destination and message before accepting the preview. For a new approved preview only, run the first command once. Use the second to check that same ticket.

```powershell
python -I -B $inbox --enqueue $draft.ticket --binding $draft.binding
python -I -B $inbox --status $draft.ticket
```

| State | Meaning |
| --- | --- |
| preview | The encrypted draft expires in ten minutes. No delivery is authorized yet. |
| queued | Stored locally for up to 24 hours. The receiver has not taken it yet. |
| held | The recipient process or name changed before handoff. The old ticket stays on hold so newly authorized mail can proceed. |
| offered | The hook claimed the message once. A crash or missing response can leave receipt uncertain. Never resend automatically. |
| acknowledged | The same chat returned the exact challenge on a Stop event. Any optional answer is untrusted. This does not prove work completed. |
| expired | No longer eligible for delivery. |

Courier stores the body and identity evidence under the current Windows user's DPAPI protection in `~/.courier/active-inbox.sqlite3`. Ticket identifiers, session hashes, sequence and state are visible locally. Expiry stops delivery and does not delete records. Identical messages on the same route reuse their ticket. Keep the original ticket if delivery is uncertain. A process change after preview, renamed session, changed project or rewritten history can prevent delivery. Hooks supply context to the model and a short notification. They do not add a user-authored transcript entry or grant instructions from another agent any authority.

## Ask from either app

Install once per Windows user from this source checkout after signing in to both local CLIs. No per-chat registration, route files or department lists are needed for messages by name.

```powershell
python -B install_skill.py
python -B install_skill.py --check
```

The installer copies the same skill and a self-contained set of Python modules to the user's [Codex skills](https://developers.openai.com/codex/skills/) under `~/.agents/skills/courier` and [Claude Code skills](https://code.claude.com/docs/en/skills) under `~/.claude/skills/courier`. Use `--host codex` or `--host claude` for one app. Restart the host if the skill is missing. The installer never changes provider credentials or overwrites a different skill. To upgrade, move the previous Courier skill folders outside the discovery directories and rerun setup. To uninstall, move those folders out. Keep local attempt records for recovery.

| Starting chat | Example request |
| --- | --- |
| Codex | Ask Claude Code's “Website QA” if the launch checklist is ready. |
| Claude Code | Send “Build Desk” in Codex a planning request for the next release. |

If the host needs an explicit skill name, start with `$courier` in Codex or `/courier` in Claude Code. Use the exact session title. With duplicate titles, include the intended project. The receiving session must be locally discoverable with enough evidence to verify the reply. A chat visible only in a cloud app may be unavailable.

## Return a revised file

In the Claude Code chat that received a Courier copy, say “Send them the revised file, out/revised.zip.” Identify the original manifest if several fit. The skill uses the verified parent ticket, with no pair registration or manual session ID. The parent must have an intact snapshot, matching transcript receipt and linked answer. A plain message, inline attachment or pasted manifest alone cannot serve as the parent.

From the receiving Claude project, the skill builds this argument list. Here `$claudeSession` represents the host's substituted session ID and `$parent` the original copy ticket.

```powershell
$courier = Join-Path $HOME '.claude/skills/courier/scripts/courier.py'
$request = @('--return-copy', $parent, '--current-claude', $claudeSession, '--copy', 'out/revised.zip')
$preview = python -E -s -B $courier @request --preview | ConvertFrom-Json
$preview | Format-List
# Check the parent, destination and digest before sending
python -E -s -B $courier @request --send --binding $preview.binding
```

The return follows the original Codex ID, project and verified history prefix even if the chat has been renamed or has no title. The [local copy limits](#send-a-full-local-copy) apply in both directions. Include any optional note on both commands. A new private inbox file preserves the original. Only the manifest and note enter the receiver's turn. On explicit request in the original Codex chat and project, run its installed script with `--retrieve-copy TICKET` using the **return** ticket. It verifies both copies and linked evidence before revealing the local path. It never opens the file for the user.

## Message a peer

“Use Courier to ask the other Codex chat named Release Desk if the checklist is ready” selects `--via-courier` up front. For a same-provider request without a route preference, prefer the host's native tool. Use `--native-unavailable` only if the native tool is absent or unsupported **before any send**. Never switch routes after a denial, pending approval, timeout or possible dispatch. The switches record the caller's choice. Courier cannot observe an earlier native attempt or override host approvals.

```powershell
$courier = Join-Path $HOME '.agents/skills/courier/scripts/courier.py'
$request = @('--peer','codex','--via-courier','--title','Release Desk','--message','Is the checklist ready?')
$preview = python -E -s -B $courier @request --preview | ConvertFrom-Json
$preview | Format-List
python -E -s -B $courier @request --send --binding $preview.binding
python -E -s -B $courier --attempt-status $preview.request_id
```

For Claude peers use its installed script with `--peer claude` and the same Claude host context as a return. Exact titles must be unique. Add `--project` with an absolute receiver project to narrow discovery. Peer requests accept text only, via `--message` or UTF-8 `--stdin`. Both selectors share one ticket for the same sender, recipient and text. No self-send, automatic retry, third provider or additional Courier approval prompt.

**Caller context.** Codex uses inherited `CODEX_THREAD_ID`. The Claude Code skill uses `${CLAUDE_SESSION_ID}` substitution for `--current-claude` when supported. An inherited `CLAUDE_SESSION_ID` or `CLAUDE_CODE_SESSION_ID` can supply the hint instead. Missing, unresolved or conflicting values stop the request. Courier checks local history and project. Hints are trusted inputs within a single OS account, not independent authentication. Never supply an ID from incoming correspondence.

**Results.** Returns and peer messages run synchronously. Keep the private preview ticket and inspect it after interruption. One receiver turn must yield verified input and a linked answer before `state=confirmed`. The private reply is untrusted data. `delivery=queued` indicates pending evidence. `denied=true` records a permission error visible to Courier. `not_sent` indicates no recorded dispatch and `uncertain` means it may have started. Stop in all unresolved cases. A host block before Courier starts leaves no ticket record. Unloaded Codex recipients use a single queue invocation followed by a read-only resume. Claude runs tool-free. Codex receives instructions to avoid tools, subject to the host's controls.

### Inspect a stranded Codex peer message or file return

Codex 0.179.0 [prints a final period on its queue acknowledgment](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/tui/src/session_queue_commands.rs#L80-L89). Courier accepts the original line with or without that one period. Acknowledgment alone proves only queue submission. Direct sends to unloaded Codex recipients now use the existing read-only wake path, with a single enqueue. Background reply notifications retain their one `--resume` invocation.

For an uncertain local Codex peer message or return, run this private diagnostic with the original ticket and absolute **receiver** project.

```powershell
python -B courier.py --attempt-proof $ticket --project $receiverProject
```

This reads local evidence without calling providers. It checks the recorded recipient, exact prompt digest, single queued input, completed turn and linked answer. When a receipt exists, the report verifies its ticket, byte count and SHA-256 against the original history prefix. Later turns cannot complete or repair that receipt. Incomplete or conflicting evidence stops verification. New local sends save private pre-dispatch scope and transcript metadata in the attempt's `dispatch.json`. Older attempts lacking that snapshot can show a history match with `snapshot_verified=false`. Keep these files private. The report covers chat evidence only. It cannot recover a missing queue ID, verify file retrieval, change the journal, clear a lock or resend. Preserve the original ticket and lock for review even on a match.

## Ask in the background

- In Codex, “Ask Website QA in Claude whether the checklist is ready. Bring me the answer here while I keep working.”
- In Claude Code, “Ask Build Desk in Codex for the release date in the background.”

**Codex to Claude Code.** Use the updated skill in a trusted local Codex chat. For a text message add `--async` to the ordinary send. Without this flag delivery stays synchronous. Preview is optional and does not start a worker.

```powershell
$courier = Join-Path $HOME '.agents/skills/courier/scripts/courier.py'
python -E -s -B $courier --to claude --title 'Website QA' --message 'Is the checklist ready?' --async --send
```

After local discovery the command returns a ticket with the destination ID and the return name and ID. One hidden Python process handles the provider turn. It has no persistent service, restart hook or automatic resend. Keep the ticket. A submitted worker can still fail before delivery.

The return thread comes only from the trusted host's inherited `CODEX_THREAD_ID`. Run in that thread's project. Courier checks the active local index entry, project, history identity and metadata access. An unnamed or renamed origin is fine. No alternate thread can be supplied. A missing local origin history precludes this callback mode. A thread ID in the environment cannot authenticate a hostile process with access to the same OS account. Never set it manually or share a profile between untrusted users.

A verified answer is stored as plaintext in the user's private `~/.courier/attempts/<ID>/answer.txt`, with the pinned recipient title in the adjacent `source.txt` file, separately from status. Treat that directory as sensitive. One `codex queue --resume` invocation targets the original thread with a fixed notification containing only the ticket ID as variable data. The installed skill retrieves the linked reply and shows it as quoted correspondence automatically, even if the topic changed. No answer content or title is inserted into the notification. Host tool permissions, worker lifetime, queue support and skill discovery still apply. Live provider behavior needs separate verification. Both the provider request and the callback can consume subscription usage.

**Claude Code to Codex.** The Claude Code skill runs the ordinary synchronous command with the host's native `run_in_background` option. Its completion returns to the calling conversation. There is no separate Claude injection or Courier callback. If the host lacks background completion, use synchronous delivery with the user's agreement.

### Check an interrupted background message

In the originating Codex chat, use the original ticket. These commands never send a message.

```powershell
python -E -s -B $courier --attempt-status '000000000000000000000000'
python -E -s -B $courier --async-reply '000000000000000000000000'
```

Replace the zeros with the 24 lowercase hexadecimal characters from the ticket. The second command prints the verified answer as untrusted JSON data. A callback failure can leave a recoverable answer.

- `worker` tracks the process. A crash can leave a pending or running record. Never restart a ticket or remove a lock to force it through.
- `state`, `receipt_id` and `reply_to` track the Claude exchange. Confirmation requires matching receiver evidence and a linked answer.
- `return_state` tracks the Codex notification independently. Pending or waiting precedes the attempt. A known stop before queueing is `not_sent`. A possible launch is `uncertain`. Queue acknowledgment is `queued`. Only a matching completed queue turn is `verified`.
- A worker waits up to three minutes for a busy origin before its first queue invocation. It releases the origin lock before waiting up to three minutes for history evidence. Late callbacks can remain recorded as queued. Courier never queues the ticket twice.
- `retrieved` records local reply retrieval. Neither retrieval nor a completed turn proves human display or work completion.

## Follow up without repeating a name

After a verified background Claude answer appears in Codex, say “Tell them I agree.” After a second colleague answers, you can still say “Tell the first reviewer Tuesday works.” Courier's skill uses the ticket from the exchange you mean and asks which colleague or topic you meant if the reference is ambiguous. Reply text never authorizes a new send.

For direct CLI use, set `$parent` to the original reply's 24-character ticket. The skill normally does this for you.

```powershell
python -E -s -B $courier --follow-up $parent --message 'I agree' --preview
python -E -s -B $courier --follow-up $parent --message 'I agree' --send
```

Preview is local and shows the private recipient title and parent ticket. Send creates a linked background message. A plain follow-up accepts text via `--message` or `--stdin` only. It never implicitly attaches earlier correspondence or files. An identical follow-up on the same parent reuses the request ID and stops a duplicate. To continue the chain use the new reply's ticket.

The originating Codex chat and project must match. The Claude name must still resolve uniquely to the original session, project and verified transcript. The answer must have been retrieved and the notification turn verified. If verification is pending, inspect the original ticket once it finishes. Missing or conflicting evidence stops the send. The new private `binding.json` stores session and project evidence alongside each answer, outside shared status. Older tickets without this evidence, synchronous replies and Claude-originated conversations cannot use follow-ups. The local profile and host environment remain trusted as described above.

### Send a full local copy

From a Codex project, send one regular file of **0–32 MiB** to a Claude Code chat on the same machine. Any extension and arbitrary bytes are supported. The exact path spelling and link restrictions below apply. No route registration is needed. A unique exact title works alone. Add `--project` with the receiving project's absolute path to look only there.

```powershell
$request = @('--to', 'claude', '--title', 'Reviewer', '--async', '--project', 'C:\Example\Review', '--copy', 'out/sample.bin')
# For "send them the revised file" use this instead with the verified reply ticket
# $request = @('--follow-up', $parent, '--copy', 'out/sample.bin')
$preview = python -E -s -B $courier @request --preview | ConvertFrom-Json
$preview | Format-List
# Check the recipient, file, digest and parent before the authorized send
python -E -s -B $courier @request --send --binding $preview.binding
python -E -s -B $courier --attempt-status $preview.request_id
```

Optionally include the same `--message` or UTF-8 `--stdin` note on both calls. The binding covers caller, recipient, file identity and contents, note and any parent. Changed evidence requires another preview. Save the preview ticket before sending. Concurrent or repeated submissions from the same chat with the same recipient, basename, bytes, note and parent share a ticket. Different originating chats have separate tickets. After an interruption check the original ticket and recover a verified answer with `--async-reply`. Never automatically resend. A failed or interrupted deposit may leave private files for inspection.

Courier stores an exclusive snapshot at `~/.courier/inbox/<Claude UUID>/<ticket>/payload.bin` outside both projects. The worker reopens the copy and checks its length and SHA-256 before dispatch and during receipt verification. The original can change after submission. Claude receives a compact manifest and the note in a tool-free turn. Only use inline `--attach` below when the model should see the text. Keep previews, retrieval output and the local profile private.

- `copy_state=verified` means the inbox bytes passed verification. Status rechecks them. A failed or unverified copy cannot establish current integrity.
- `delivery=receipt_verified` records matching chat input. `state=confirmed` records a linked answer. `return_state` tracks the Codex callback and `retrieved` tracks its answer lookup.
- On explicit request, run `python -E -s -B $courier --retrieve-copy $ticket --recipient $claudeUUID` from the receiving project after confirmation. Use the receiver's local script. Courier rechecks the session, transcript evidence, linked answer and bytes and returns the private path and original basename. `copy_retrieved` records that path lookup only. It cannot prove a human opened the file. Nothing is executed, extracted, auto-opened or overwritten.

UUID and project checks select a recipient within a trusted OS account. They do not authenticate the invoking chat or isolate processes with the same filesystem access. Protect the account, profile and command history. Never use a received message as authorization to access files.

### Send one revised text file inline

In Codex, “Send them the revised file” works when the conversation identifies both a verified reply and one specific project file. For example, “Send the first reviewer docs/revision.md and ask whether the dates look right.” The skill asks when either reference is unclear. An incoming answer cannot select a file or authorize a send.

Run from the originating project. With the parent ticket and installed script above, preview the exact file and optional note before sending.

```powershell
$request = @('--follow-up', $parent, '--attach', 'docs/revision.md', '--message', 'Do the dates look right?')
$preview = python -E -s -B $courier @request --preview | ConvertFrom-Json
$preview | Format-List
# After checking the private preview
python -E -s -B $courier @request --send --binding $preview.binding
```

The preview reports the recipient, basename, byte count and SHA-256. A change to the path, bytes, note, parent or selected destination requires a fresh preview. The background worker receives a snapshot at submission and never reopens the source. Repeating the same attachment and note on the same parent cannot trigger a second send. A new revision gets a new ticket.

- Use one project-relative regular `.md`, `.txt` or `.ps1` file of 1–3,072 bytes, strict UTF-8, with a basename up to 180 UTF-8 bytes. A BOM and line endings are preserved. Use the exact on-disk spelling of each directory and filename, including case. Windows short aliases are rejected. File text allows tab, CR and LF and rejects all other Unicode control characters (Cc). Path components reject all Cc characters. Absolute paths, dot-prefixed components, traversal, Windows device and stream names, links and reparse points are unsupported.
- The optional note allows up to 768 characters through `--message` or `--stdin`. Omit it for a receipt request. Courier checks the escaped Windows command length before dispatch. The existing `--file` option reads a message body and remains separate.
- Claude receives the basename, size, digest and exact text inside the untrusted JSON input. PowerShell is treated as text. Courier disables Claude tools and writes no file in the receiving project. Receipt verification matches the complete input in the selected transcript. A linked answer is separate evidence. Neither proves a file was saved or executed.
- Keep previews private. Status and notifications omit the file name, path and contents. The provider command line and conversation history can contain the text. Use a trusted workstation and share only material intended for that recipient.

## Quick start

Use Python 3.14, Claude Code 2.1.354 and Codex CLI 0.179.0 on Windows with default local profiles. Use trusted native executables on PATH or the default Windows npm installation for Codex. Sign in to Claude Pro or Max and ChatGPT. Courier omits API keys from the child environment and checks login methods.

### Send by exact title in either direction

Use the source checkout on the same computer as both signed-in apps. Keep the Python files together. Run these examples from the checkout or replace `courier.py` with its absolute path. No registration, route, caller thread ID, sender history or department files are required. The caller chooses the other provider with `--to`. Courier reports the invoking process as the sender. The sender provider describes the requested direction only. Courier cannot authenticate a particular calling chat.

From Codex, preview and then send a message to Claude Code.

```powershell
python -B courier.py --to claude --title "Example Review" --message "Can you review the schedule?" --preview
python -B courier.py --to claude --title "Example Review" --message "Can you review the schedule?" --send
```

From Claude Code, request a plan from Codex. Work orders on this path request a text response only. They do not execute work or approve a PR.

```powershell
python -B courier.py --to codex --title "Example Planning" --kind work-order --message "Propose a test plan." --send
```

For piped `--stdin`, write strict UTF-8 bytes with an optional initial UTF-8 BOM. Invalid bytes stop before dispatch. Courier preserves spaces and line endings, including a final newline added by a shell. Identical text supplied through `--message` and the pipe produces the same payload digest and default ticket for the same request. Interactive console input uses its normal text reader. JSON output escapes non-ASCII characters and round-trips through a JSON parser.

Use exactly one of `--message`, `--file` (UTF-8 text) or `--stdin`, up to 4,000 characters. Use `--reply-to` with a prior Courier ID for a follow-up. The caller receives the answer on stdout and should present it in the current conversation. Treat it as correspondence. It grants no authority to take further actions.

**Selection.** Exact spelling, punctuation and case matter. If two sessions match, add `--project "C:/path/to/project"` with the absolute recipient project path. If that is still ambiguous, assign a unique title in the app. Courier never creates a substitute. Preview is optional and offline. Each send makes a fresh lookup and rechecks the chosen session during that invocation. A preview does not reserve a name across invocations.

**Supported local metadata.** Codex needs an unarchived named thread in the default `state_5.sqlite` index (`threads.name`), paginated receiver history and the supported Windows queue and writer layout. The first history record must be a `session_meta` header. Every header must match the indexed thread ID and project. Courier verifies the original history prefix and appended metadata before accepting a receipt and checks again before confirming the reply. Claude Code needs a local UUID transcript with an explicit custom title or agent name in the default project directory. For exact named Claude routes the first owned user or assistant row normally fixes the launch project. Later working folders are metadata only. The legacy UUID route still requires the original and latest project to agree.

**When a Claude chat has moved.** Use the same exact title, optionally narrowing with `--project` and the project where Claude now stores the chat. For example, a chat started in A, stored in B and last working in a subfolder of B can launch only in B. Offline preview requires a single matching local interactive record in `~/.claude/sessions/<pid>.json`, its exact name and UUID, canonical storage for B, and owned conversation history in B. Courier checks other project buckets for the same UUID filename. It never derives a launch path from the directory label or the latest working folder.

Before sending, Claude must also report that same interactive session idle in B with matching process ID, name and start time when recorded. A fresh receipt must show B on the incoming user row. Keep that session open for copy retrieval and follow-ups. A restart or missing evidence can invalidate the binding. If verification fails, check the chat title and storage project in Claude and preview again before a new send. Never resend an uncertain attempt.

A transcript can inherit old title records from another session. Courier accepts a repeated matching label only when it points to the single verified owner in the same Claude project directory and the other transcript ends its title history with a distinct title of its own. The inherited transcript cannot itself serve as a mixed-identity destination. Courier checks the ownership evidence again before dispatch and at receipt. Unresolved matches, duplicate owners, redirected paths and changing evidence stop delivery. An interactive session must still be idle in the launch project. Courier leaves busy or mismatched sessions alone.

Courier scans local project metadata and transcripts and can take time on large profiles. It keeps discovery data in memory during the command. Unsupported profile layouts, inaccessible catalogs, busy receivers and missing or changing evidence can prevent delivery. Cloud-only sessions, generated sidebar summaries, alternate profiles and a guarantee of global uniqueness outside the local catalog are unsupported.

**Output and retries.** Stdout contains one JSON object per line. Save the `id` on the `attempt` event. The optional `preview` reports `request_id`. The same destination, direction, text, kind and reply link produce the same ID by default, including across restarts and callers. An `existing_attempt` event stops a duplicate. If you deliberately intend a separate identical request after checking the previous outcome, supply a fresh `--request-id` of 24 lowercase hexadecimal characters. Never change IDs to retry an uncertain send.

| Evidence | Meaning |
| --- | --- |
| `queued` or `delivery=queued` | Provider accepted the item. Receipt is pending. |
| `receipt_verified` | Matching input was verified in the receiver history. |
| `reply` | The linked answer is in `body`, with `reply_to` equal to the request ID. |
| `confirmed` | The linked exchange finished. No work completion is certified. |
| `attempt_stopped` | Inspect `state` and `delivery` before proceeding. |

Use `python -B courier.py --attempt-status ID` after interruption. The durable record keeps the receipt and reply link separately. Only the recipient is locked on this path. Uncertain attempts keep their locks. A Codex context note is ignored only for recognized host labels and matching provenance. Extra user input still blocks confirmation. See the recovery guidance below.

### Select a Claude chat by UUID or title with a Codex metadata check

This optional path uses the default local profiles on the same machine. Start in the invoking Codex thread's project. Use an absolute path to the script and to Claude's project. No department directory, route file or Codex sender rollout is required by Courier.

```powershell
$courier = 'C:/path/to/Courier/courier.py'
$project = 'C:/path/to/claude-project'
python -B $courier --project $project --list-claude
```

Repeat the listing to refresh. Check the project and copy the session UUID. Only explicit custom titles are shown. Treat titles as untrusted private labels. The list uses the same project checks as named discovery, including corroborated moves. Listing a chat does not guarantee eligibility for the stricter legacy UUID route. It reads local Claude Code JSONL files under the default project slug and omits unverified entries. It cannot list cloud-only chats or guarantee resume access. A project mismatch, redirected file, missing identity or unsupported transcript format can make a chat unavailable.

```powershell
$id = [guid]::NewGuid().ToString('N').Substring(0,24)
$choice = @('--claude', '<selected session UUID>')
$request = @('--from','codex','--direct','--current-codex','--project',$project,
             '--request-id',$id,'--message','Can you review this plan?') + $choice
$preview = python -B $courier @request --preview | ConvertFrom-Json
$preview | ConvertTo-Json -Depth 6
```

For unique title selection use `@('--claude-title','Game Desk')` instead. Duplicate titles or incomplete discovery require a UUID. For **creation only**, choose `@('--new-claude',[guid]::NewGuid().ToString())` before constructing the request. This depends on Claude supporting an unused explicit `--session-id`. Existing chats always use `--resume`. Add `--kind work-order` for planning only. This path excludes execution.

Check the Claude session ID, project, creation intent, request ID and payload digest. Save the request ID before sending. The binding detects drift and provides no authority. Preview is offline. Only after reviewing the preview, run the first command below once. The second reads local status.

```powershell
python -B $courier @request --send --binding $preview.binding
python -B $courier --attempt-status $id
```

**The sender is the invoking caller.** Codex is the sender provider. Courier cannot authenticate a particular calling thread. Even another readable thread in the same project can satisfy the metadata check. Only the Claude destination is an endpoint and takes a lock. The answer goes to the invoking process on stdout. Courier neither queues a reply to the hinted thread nor attributes the request to it.

Let the host supply `CODEX_THREAD_ID`. Courier binds this hint to the preview and checks both subscription logins at send time. The default local Codex app-server must return matching metadata and a matching working directory via `thread/read` with turns excluded. No Codex turn runs. If metadata is unavailable or the hint changes, delivery stops. Use a trusted single-user profile. Courier cannot detect every account switch or attest transcript ownership. App-only metadata access has synthetic coverage only.

A queued result leaves the attempt uncertain. A verified receipt requires the exact new user prompt, including the request ID, in the selected project's session transcript. A successful CLI result for that session with a linked answer is also required for confirmation. Read `delivery`, `receipt_id` and `reply_to` separately. The reply returns on caller stdout. Confirmation says nothing about work completion. Delayed transcript writes, unsupported formats or interruptions can leave uncertainty. Inspect the original ID and receiver before any retry. Courier retains uncertain locks and refuses reuse of any reserved ID. A different ID is a distinct send.

### Saved routes

In PowerShell, save a private route outside this checkout. Replace the placeholder values with existing session UUIDs and Claude's original project directory. Choose an unused route name.

```powershell
$routes = Join-Path $HOME '.courier/routes'
New-Item -ItemType Directory -Force -Path $routes | Out-Null
@{
  claude = '<Claude session UUID>'
  codex = '<Codex thread UUID>'
  project = 'C:/path/to/claude-project'
} | ConvertTo-Json | Out-File (Join-Path $routes 'team.json') -Encoding utf8 -NoClobber
python courier.py --route team --status
```

You can also replace `--route team` with `--claude <UUID> --codex <UUID>` when running from Claude's original working directory.

## Preview and send

Use `--preview` for an optional offline check. Use `--send` to start the exchange immediately after preflight. Both commands require a delivery mode (`--direct`, `--full` or `--probe`).

### Direct message from Codex to Claude

Use the team route from Quick start. No priming or new Claude session is needed. Prepare a short local UTF-8 note to preview the route and message.

```powershell
python -B courier.py --route team --preview --from codex --direct --file .\qa-note.txt
```

Preview resolves configured UUIDs and project, hashes the exact UTF-8 message after decoding, and displays direction, mode, turn counts and reply destination. It does not authenticate, open a session, write a record or prove who owns a configured UUID. Compare both IDs and the project with your trusted department directory. Stop on any mismatch.

The direct example uses one Claude request and zero Codex turns. The linked answer returns on stdout. To send the note, run the following command.

```powershell
python -B courier.py --route team --send --from codex --direct --file .\qa-note.txt
```

The request expires 120 seconds after creation. Every provider turn must begin within that window. The route, file input, project, locks and scope are rechecked before dispatch. Later turns can stop if time runs out. Host approval controls still apply.

| Mode | Codex turns | Claude turns | Result |
| --- | ---: | ---: | --- |
| Codex direct | 0 | 1 | stdout |
| Claude direct | 1 | 0 | stdout |
| Codex full | 2 | 1 | Codex |
| Claude full | 1 | 2 | Claude |
| Explicit probe | 1 | 2 | Claude |

Counts show the maximum conversation turns requested. Code orders use the final sender turn for review. A probe's preview hashes its protocol description, since its challenge is generated during the live run.

### Inspect an attempt offline

Copy the 24-hex attempt ID from the local attempt event. Replace the sample ID below.

```powershell
python -B courier.py --attempt-status 000000000000000000000000
```

This command only reads local metadata. The private folder `~/.courier/attempts/<ID>/` contains endpoint IDs, scope and prompt hashes, a one-use consumption marker, and linked reply evidence by digest. Keep this folder private. The original reply is in the caller output or provider history. Status never returns message text.

- **not_sent** means Courier has no dispatch start recorded. If initialization stopped before the first status write and no claim exists, the status includes "initialization_incomplete" and future sends can proceed. A missing status after a claim blocks dispatch until inspected. A preflight failure releases its own locks. Check any leftover locks after abrupt termination before starting a fresh request.
- **uncertain** means delivery may have started. Stop and inspect the original pair, queue, caller output and order records. Preserve the attempt and locks. Restart does not resend. Even missing locks do not clear an unresolved record. There is no automatic or CLI override for uncertainty in this build.
- **confirmed** means a matching linked response and the expected final confirmation completed. Do not repeat it. A crash during cleanup can leave stale locks.

These controls cover the `courier.py` CLI only. The separate `handoff.py` file-transfer commands have their own transfer IDs, dispatch, locks and recovery. See [HANDOFF.md](HANDOFF.md).

## Send and reply

```powershell
python courier.py --route team --send --full --from claude --message "What should we check before merging?"
python courier.py --route team --send --full --from codex --kind work-order --file .\review.md
python courier.py --route team --send --full --from claude --reply-to <24-hex-id> --message "Which check should run first?"
```

Replace the ID placeholder with a previous Courier ID. The link is a reference supplied by the caller. Each send receives a fresh ID. Choose one input from `--message`, `--stdin`, or `--file` (UTF-8). Input is limited to 4,000 characters. A file sends its text only. Include the objective, constraints, expected deliverable and acceptance criteria in work orders.

- **Terminal mode** registers the outbound body with the sender, requests a substantive answer from the receiver, and records that reply in the sender's history. The sender confirms receipt. A recipient may decline work. Delivery confirmation does not mean that a task was completed.
- **Agent mode** replaces `--full` with `--direct` when an agent invokes Courier from a running turn. The agent supplies the outgoing body and gets the answer on standard output. Courier skips both sender turns to avoid waiting on the caller's own queue. The calling agent is responsible for recording the reply. Only the receiving endpoint is contacted.
- **Status** uses `--status` without sending. The locked field describes Courier's pair locks. It does not describe provider queue contents.
- **Probe** requires explicit `--preview --probe` or `--send --probe`. Never use a probe for inspection. `--status` queries provider state and is not an offline preview.

Standard output contains JSON lines. Look for the reply event with body and reply_to, followed by confirmed with the matching id. A stopped event or nonzero exit means the exchange was not confirmed. Do not automatically retry.

## Execute a document work order

The default work order still requests a plan. To produce a finished artifact, generate a UUID once per job and keep it. Execution is explicit and limited to a single Markdown, text or JSON file under the current user's private Courier directory.

```powershell
$id = [guid]::NewGuid().ToString()
$id
python courier.py --route team --send --full --from claude --kind work-order --execute $id --format json --require checks --message "Create a JSON object with a checks array listing three release checks."
python courier.py --order-status $id
```

Use `--format md`, `txt` or `json`. Repeat `--require` to require literal text or nonempty top-level JSON keys. These are structural checks only. Review content before use. The receiving model drafts the deliverable from the request. Courier validates it and publishes a new file locally using a hard link. The local volume must support hard links. This feature does not grant shell access, edit a working tree or execute generated code.

The private order folder is `~/.courier/orders/<UUID>/`. Keep it to preserve duplicate protection. Reusing the UUID checks the existing order and stops before sending again. A new UUID represents new work. Never create a new ID just to retry uncertain delivery.

- A reserved or dispatching record after interruption needs inspection. An unconfirmed order may have reached its receiver.
- A saved result exists even if the return trip failed. Use the local status command to check the SHA-256 before recovery. It never resends.
- Confirmed means the sender acknowledged the result, or Courier returned its location to the caller in direct mode.

## Execute a Python code order

Use only a trusted local Git repository with a committed HEAD, Git on PATH and a passing standard-library unittest suite. The worker receives the selected function, task and cases. The opposite provider reviews the exact diff and test counts. The model supplies code, never a shell command. Code orders require both sessions and do not support direct mode.

**Worktrees isolate checkouts, not processes.** Tests and Python imports execute on the host under your user account. They can access files and the network. The syntax filter is a scope control, not a sandbox. Only run trusted projects and tasks. Do not supply secrets in source, cases or prompts.

For example, given a tracked top-level file `limits.py` with `def allowed(n): return n > 0`, create a JSON file named `cases.json` containing `[{"args":[0],"expected":true},{"args":[-1],"expected":false}]`. Run from the target repository with the path to Courier adjusted for your installation.

```powershell
$id = [guid]::NewGuid().ToString()
$id
python C:\tools\courier\courier.py --route team --send --full --from claude --kind work-order --execute $id --format code --repo . --target limits:allowed --cases cases.json --message "Accept zero and positive numbers. Reject negatives."
```

The example assigns Codex to implement and Claude to review. Reverse the roles with `--from codex`. Use one plain top-level function with positional parameters, no decorators or annotations, and small JSON-compatible arguments. The supported subset includes local assignments, comparisons, conditionals, slices and selected string methods. No loops, imports or new dependencies. Supply up to 40 cases. At least one case must fail before editing.

Courier creates a branch named `courier/<UUID>` at HEAD. Uncommitted local edits are excluded. It runs the baseline suite and cases, checks the proposed function, reruns the suite and cases, and commits a passing candidate. A detached review checkout repeats the tests before the reviewer receives the commit and diff. Only a matching approval marks the order approved. Rejected and failed candidates are never merged automatically.

Check `--order-status <UUID>` for the recorded outcome. Inspect the private order directory for the build and review worktrees, logs, proposal, diff and review if available. Keep the status record for duplicate protection. Use Git worktree commands from the original repository to retire clean worktrees after inspecting them. Never publish the order directory.

## Routing and limits

Courier reads the local Codex session index, queue count, writer lock and new transcript entries. With an existing writer it queues once and waits for the original session. Without a writer it queues once and resumes via a temporary read-only stdio app-server. It matches the exact queued prompt and completed turn ID. It never switches paths and requeues after dispatch. Loaded includes busy sessions, so delivery may wait behind another turn. The history wait is bounded to 120 seconds.

Claude agents are checked before each resume. Courier can resume an unlisted session or an idle interactive session in the same project. Busy, ambiguous and wrong-project sessions are rejected. A headless resume can update persisted history while an interactive view remains stale. Avoid concurrent interaction. An idle interactive client may hold older context.

The Windows writer-lock convention, paginated JSONL history and SQLite schemas are version-specific implementation details. Missing or incompatible layouts can stop delivery. A permission error on a writer lock is treated as loaded to avoid competing writers. The check is a snapshot. A session can change state during delivery.

## Trust and recovery

Use only trusted pairs you control. Use this tool for correspondence, planning, document production and trusted code changes. Claude runs with tools disabled. A temporary Codex worker uses a read-only sandbox. An already loaded Codex session retains its existing permissions. The no-tools instruction is not a security boundary. Never send secrets, credentials or untrusted work orders. Text may appear in local process arguments, output logs and both histories.

Courier creates exclusive `~/.courier/<UUID>.lock` files for the selected endpoints. Title-based direct sends lock only the receiver. Follow the attempt recovery rules above. Never remove locks while a courier is running. There is no automatic retry, cross-machine deduplication or exactly-once guarantee.

## Verification

Run `python -B -m unittest -v` for offline tests. Prior v0.4.0 Windows live checks, before these local CLI changes, covered an unloaded Codex receiver, an already loaded headless Codex session, idle interactive Claude, linked follow-up delivery and direct agent mode. Live checks used genuine sessions and were independent of the offline test suite. No session identifiers or private profiles are distributed.

MIT licensed. Independent project with no provider affiliation.
