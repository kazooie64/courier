# Courier v0.4.0

Send a message or a work order between two existing Claude Code and Codex sessions on Windows. Courier chooses the delivery path, waits for one linked reply and returns it to the sender. No chat window, permanent daemon or Python dependencies are needed.

## New in v0.4.0

[Department handoffs](HANDOFF.md) add private name and alias routing, local text and binary copies, shared folder references and linked delivery receipts. A separate process verifies destination byte counts and SHA-256. A queued message still needs a matching receipt.

Extract the complete ZIP. Keep `courier.py`, `code_order.py` and `handoff.py` together. Existing route files still work. Configure the private directory separately before using `python -B handoff.py inventory`.

## Quick start

Use Python 3.14, Claude Code 2.1.354 and Codex CLI 0.179.0 on Windows with default local profiles. Use trusted native executables on PATH or the default Windows npm installation for Codex. Sign in to Claude Pro or Max and ChatGPT. Disable paid fallback and extra usage in your accounts. Runs consume subscription quota. Courier omits API keys from the child environment and checks login methods. It cannot verify billing settings.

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

## Send and reply

```powershell
python courier.py --route team --from claude --message "What should we check before merging?"
python courier.py --route team --from codex --kind work-order --file .\review.md
python courier.py --route team --from claude --reply-to <24-hex-id> --message "Which check should run first?"
```

Replace the ID placeholder with a previous Courier ID. The link is a reference supplied by the caller. Each send receives a fresh ID. Choose one input from `--message`, `--stdin`, or `--file` (UTF-8). Input is limited to 4,000 characters. A file sends its text only. Include the objective, constraints, expected deliverable and acceptance criteria in work orders.

- **Terminal mode** registers the outbound body with the sender, requests a substantive answer from the receiver, and records that reply in the sender's history. The sender confirms receipt. A recipient may decline work. Delivery confirmation does not mean that a task was completed.
- **Agent mode** adds `--direct` when an agent invokes Courier from a running turn. The agent supplies the outgoing body and gets the answer on standard output. Courier skips both sender turns to avoid waiting on the caller's own queue. The calling agent is responsible for recording the reply. Only the receiving endpoint is contacted.
- **Status** uses `--status` without sending. The locked field describes Courier's pair locks. It does not describe provider queue contents.
- **Probe** runs the original synthetic round trip when given only a pair of IDs or a route. No manual unloaded flag is needed. Legacy flags are accepted but ignored.

Standard output contains JSON lines. Look for the reply event with body and reply_to, followed by confirmed with the matching id. A stopped event or nonzero exit means the exchange was not confirmed. Do not automatically retry.

## Execute a document work order

The default work order still requests a plan. To produce a finished artifact, generate a UUID once per job and keep it. Execution is explicit and limited to a single Markdown, text or JSON file under the current user's private Courier directory.

```powershell
$id = [guid]::NewGuid().ToString()
$id
python courier.py --route team --from claude --kind work-order --execute $id --format json --require checks --message "Create a JSON object with a checks array listing three release checks."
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
python C:\tools\courier\courier.py --route team --from claude --kind work-order --execute $id --format code --repo . --target limits:allowed --cases cases.json --message "Accept zero and positive numbers. Reject negatives."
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

Courier creates exclusive `~/.courier/<UUID>.lock` files for the pair. A failure before dispatch releases them. An uncertain delivery leaves them in place. Check the original ID in both histories and inspect pending work before removing only the affected locks. Never remove locks while a courier is running. There is no automatic retry, cross-machine deduplication or exactly-once guarantee.

## Verification

Run `python -B -m unittest -v` for offline tests. The Windows live checks covered an unloaded Codex receiver, an already loaded headless Codex session, idle interactive Claude, linked follow-up delivery and direct agent mode. Live checks used genuine sessions and were independent of the offline test suite. No session identifiers or private profiles are distributed.

MIT licensed. Independent project with no provider affiliation.
