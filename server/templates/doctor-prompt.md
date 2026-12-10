# Home Cloud doctor run {{RUN_ID}}

Time on asus: {{NOW}}
Why you were started: {{KIND}}
Issue key: {{ISSUE}}

## The problem
{{SUMMARY}}

Details the hub collected:
```json
{{CONTEXT}}
```

{{OWNER}}{{FOLLOWUP}}## Home Cloud status right now (same as `python hubtool.py status`)
```json
{{STATUS}}
```

## The last chat messages (oldest first)
{{CHAT}}

## What to do
Follow the rules in CLAUDE.md. In short: use only `python hubtool.py <command>` (one command per PowerShell call);
never touch trades, secrets or the owner's files; diagnose with `status`, `devices`, `agent <device> diag` and the
logs; fix with the safe actions (rescan, restart-sync, start-sync, st rescan, st restart); ask the owner with
`ask` only when the decision is really theirs; finish with `resolve "<what fixed it>"` or `say "<what you found>"`.
Keep every message to the owner short and plain - they read it on a phone.
