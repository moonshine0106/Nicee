# Provider expansion: Phase 1 verification and handoff

Base: the public Nicee snapshot `b2cbb8d`. This phase adds DeepSeek Harness and OpenCode without replacing the existing Antigravity or Codex protocol adapters. See [Phase 2 offline verification for Claude Code](claude-code.md). No SQLite schema change.

## What to verify

- Windows subprocess resolution covers the installed native executables and the approved literal npm shims without executing shim text as a shell.
- Discovery differentiates installed, authenticated or unknown, and explicitly available models. A model catalog or a successful ACP handshake is not proof that an inference request will succeed. Existing user presets are not rewritten to substitute a different model.
- A user approval maps only to an explicit single-use option. Verify decline and cancellation, budget dispatch accounting, IPC generation fencing, and that local L2 does not inherit model credentials. The local worktree tier is not OS filesystem isolation.
- Manual same-provider or partial review is visibly labelled. Users can open the complete fixed-SHA diff before the native final confirmation; protected-path authorization, valid L2, the expected candidate SHA, and target-ref checks still apply. Unattended policy merge still requires strict L2 and a complete, independently sourced review.

## Windows acceptance (real inference is a separate step)

Bind a disposable local Git repository with no remote or secrets. Run a small task with DeepSeek Harness as plan, implementation, and review. Use a cheap local L2 command with a known result, observe a genuine approval and verify the candidate, then confirm a real merge only in that fixture. Check attempt and budget accounting, and separately exercise cancellation. If the provider is not ready, report that directly and do not silently select a different provider.

OpenCode's paid/live trial is optional. No sign-in, subscription purchase, provider config write, or publication is part of offline verification. Do not count a fake transport or real handshake as live workflow delivery.
