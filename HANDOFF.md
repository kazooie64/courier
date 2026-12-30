# Department handoffs in Courier v0.4.0

Use `python -B handoff.py` in the Courier checkout. Existing `courier.py --route` pairs are unchanged. This Windows feature connects one named Codex session and one named Claude Code session on the same trusted local account. It uses subscription logins and the same default profiles as Courier. No daemon or dashboard is needed.

## Directory

Create a private JSON array at `~/.courier/departments.json`. For each endpoint specify:

- `provider` (codex or claude), `id` (existing UUID), `project` (absolute working directory), `name` (exact current title) and `aliases` (nonempty list, canonical provider-qualified alias first).
- For Claude include `history`, the absolute JSONL path in the default Claude projects directory. The UUID, project and most recent name must match. Codex uses its local index and existing paginated history. Ambiguity or changed bindings stop delivery.
- For approved file pairs set absolute `outbox` on the sender, `inbox` on the recipient and a shared `references` directory on both endpoints. Precreate these local directories outside Git. Omit file settings on text-only endpoints. Choose dedicated roots with trusted writers. Paths, names, manifests, messages and history are private. Never put secrets in them.

Replace every placeholder and example path before use. Reverse transfers use the opposite endpoint's inbox and outbox.

```json
[
  {
    "provider": "codex", "id": "<Codex UUID>", "name": "<Codex title>",
    "aliases": ["codex.team"], "project": "C:/Projects/team",
    "inbox": "C:/Exchange/codex/in", "outbox": "C:/Exchange/codex/out",
    "references": "C:/Exchange/shared"
  },
  {
    "provider": "claude", "id": "<Claude UUID>", "name": "<Claude title>",
    "aliases": ["claude.team"], "project": "C:/Projects/team",
    "history": "C:/Users/<user>/.claude/projects/<project>/<Claude UUID>.jsonl",
    "inbox": "C:/Exchange/claude/in", "outbox": "C:/Exchange/claude/out",
    "references": "C:/Exchange/shared"
  }
]
```

Run `python -B handoff.py inventory` to inspect identities without sending. Identified means the local binding checks passed. It does not guarantee availability or receipt. Directory names are exact case-insensitive matches. Never guess a destination based on similar titles.

## Delivery

```powershell
$id = [guid]::NewGuid().ToString()
$id
python -B handoff.py send $id --sender codex.team --recipient claude.team --message "Review packet" --file note.txt --file sample.bin --folder project --witness marker.txt
python -B handoff.py status $id
python -B handoff.py verify $id
python -B handoff.py resume $id
```

Replace the example aliases and relative names with your configured values. Use up to 12 files and one optional folder with a relative witness. The message limit is 4,000 characters. File data streams in chunks independently. Courier copies raw bytes into a new recipient inbox subfolder named after the UUID. It never executes them. The manifest maps the original relative names to numbered blobs. A folder reference reads just the specified witness file in place. It never copies the directory tree or attests to other contents.

When called from Codex, the verified receipt returns to the caller on stdout. When sending from Claude, Claude originates the manifest, Codex receives it, and Claude confirms the verified receipt. The CLI hashes source bytes, then a separate verifier process reopens the destination blobs and shared witness and compares SHA-256 and length. The model acknowledges the linked manifest only. The verifier performs the file checks. Manifests are untrusted data. Restrict use to trusted conversations and projects. Existing session permissions still apply.

For a loaded Codex target that must process its own incoming transfer after its current turn ends, add `--defer` to the Claude-originated send. The queued turn requests a local `resume` from the receiver using the same UUID. Resume checks the actual queue-triggered user event before issuing the linked receipt. Normal Codex routing waits for the specific completed turn and wakes an unloaded session through the temporary worker.

## Recovery

Private records are in `~/.courier/transfers/<UUID>/state.json`. Keep them for deduplication. Pending items need a same-ID resume once the provider is available. Queued or dispatching does not establish receipt. Received establishes the linked chat event. Verified means the separate verifier matched every digest and size. Confirmed records return delivery. A failed copy or integrity mismatch is terminal. Restartable verifier errors leave the prior phase intact.

A session reservation remains during uncertain delivery. Resume reconciles the exact history without blindly requeueing. A duplicate send never repeats the notification. For an interrupted or unresolved send, inspect the queue and both histories first. Only after confirming no ongoing work use `python -B handoff.py abandon $id --reconciled`. This does not recall a message. It closes the local record and releases its reservations. Restore any missing or changed directory binding first. No global exactly-once guarantee or unattended polling is provided.

Do not change roots or files during delivery. Filesystem checks reject traversal, reparse points and hard links. This single-user workflow assumes no hostile concurrent mutation. Inspect all incoming files before use.
