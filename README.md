# Courier

Run one synthetic Claude Code → unloaded Codex → Claude Code round trip on Windows. Both endpoints are existing local conversations. No UI automation, permanent daemon, or third-party Python packages.

**Experimental v0.1.0.** This is a connectivity check. It only exchanges a generated marker, an acknowledgment and a receipt. It does not relay arbitrary tasks, synchronize open windows or transfer files.

## Before running

- Tested with Windows, Python 3.14.5, Claude Code 2.1.354 and Codex CLI 0.179.0. Use native executables on PATH or the standard Windows npm installation of Codex.
- Use trusted local installations, profiles and projects. Sign in using Claude Pro or Max and ChatGPT. Disable extra usage and paid fallback in both accounts first. A run consumes subscription quota. Login checks cannot verify billing settings. The child environment omits API keys.
- Use the default profiles. Run from the Claude session's original directory. Use only sessions you control and have permission to message. The ping and replies remain in both providers' histories.
- Independently confirm the Codex thread is unloaded (for example, desktop thread metadata showing `notLoaded`) and reserved for this test. An idle or hidden window is insufficient. The temporary worker cannot establish desktop state. Keep other senders and clients away during the run.
- Prefer an inactive Claude session. For a listed idle interactive session in the same directory, `--allow-idle` permits a headless resume. Leave the interactive client untouched. Its view can lag behind persisted history. Busy sessions are rejected.

## Run in PowerShell

```powershell
$script = (Resolve-Path .\courier.py).Path
Set-Location "C:\path\to\claude-project"
python -B $script --claude "<Claude UUID>" --codex "<Codex UUID>" --unloaded
```

Replace both placeholders. Add `--allow-idle` only under the conditions above. The unloaded flag is an operator assertion. A successful run exits 0 and ends with a JSON line containing `confirmed`. Treat logs as private.

## Delivery contract

1. Acquire an exclusive local target lock. Check login methods and the pending queue. Claude chooses a suffix for a fresh challenge in one restricted tool-free turn.
2. Start a temporary Codex app-server over stdio. Check the worker is empty and recheck the target queue. Enqueue exactly once and call `thread/resume` with read-only sandboxing and approvals disabled. This replaces best-effort CLI wake-up on machines without a daemon.
3. Require one exact assistant ACK on a completed turn in the requested thread. Shut down the worker. Pass the ACK back to the same Claude session and require an exact linked receipt.

The queue check reads only a count from the default Codex queue database in read-only mode. It depends on a private schema and stops on incompatibility. No provider database writes are made by this script. CLI output formats and the experimental app-server protocol can change. A read-only sandbox still permits reads. The Codex prompt requests no tools but cannot guarantee tool isolation. Use trusted, nonsensitive sessions.

## Recovery

On failure, check both histories and the pending queue before doing anything else. A timeout can leave a queued message or a completed turn. The lock at `~/.courier/<Codex UUID>.lock` remains after failure. Remove only that lock after verifying that no run or pending delivery remains. There is no automatic retry. A lock covers this tool on one local profile. It cannot prevent another application racing the queue checks.

## Verification

Run `python -B -m unittest -v` in the repository. CI uses offline fixtures only. For a live acceptance check, record unloaded status independently, then confirm one queue-triggered turn and matching PING, ACK and RECEIVED markers across the two original histories. Never publish raw logs.

The initial Windows live test completed in 20.75 seconds after login preflight. The queue check was run externally for that test and then integrated and checked separately. No manual opening of either conversation was required.

MIT licensed. Independent project with no affiliation to either provider.
