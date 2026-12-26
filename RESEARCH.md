# Cross-agent context — options reviewed

- **AGENTS.md:** the official format describes a dedicated, open entry point for coding-agent instructions.[1] Adopt this as the short index, with a separate Claude Code entry pointing at it.
- **GitHub Spec Kit:** its workflow turns a spec into a plan and tasks.[2] Adopt the separation of agreed requirements and execution state; no framework installation is needed for this project yet.
- **OpenSpec:** its model separates canonical specifications from proposed changes and detailed execution plans.[3] Adopt that distinction via explicit approval gates and a short handoff; formal change directories can wait until concurrent changes justify them.

**Recommendation:** plain Markdown in a shared, versionable project directory. Put requirements only in `PROJECT_SPEC.md`; keep evidence, environment and current progress in `HANDOFF.md`. Avoid a new agent database or workflow framework now. Bilibili was searched as a secondary route, but the page fetch was blocked; the recommendation uses the primary docs above.

## Sources

[1] https://agents.md — AGENTS.md
[2] https://raw.githubusercontent.com/github/spec-kit/main/README.md — GitHub Spec Kit
[3] https://raw.githubusercontent.com/Fission-AI/OpenSpec/main/docs/concepts.md — OpenSpec Concepts