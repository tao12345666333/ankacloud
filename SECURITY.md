# Security Policy

## Reporting a Vulnerability

If you find a security vulnerability in ankacloud — especially anything involving
sandbox isolation, credential handling (GitHub tokens, E2B secrets), or
cross-thread data access — **do not open a public issue**. Please report it
privately so we can fix it before it is disclosed.

- **Preferred**: email the maintainer (see the git commit author / release notes
  for the current address), or open a [security advisory on GitHub](https://github.com/tao12345666333/ankacloud/security/advisories/new).
- **Include**: affected version(s), a minimal reproduction, and your suggested
  severity if you have one.

We aim to acknowledge reports within 3 business days and ship a fix as soon as
the impact is understood. If you prefer, you can just open an issue with
`[security]` in the title and we will triage it privately first.

## Security Model (in short)

- ankacloud is a **single-user** control plane (FastAPI + SQLite). Threat model
  assumes the operator is the only user; the Web API should be bound to
  localhost or protected by `ANKACLOUD_WEB_TOKEN` when exposed.
- Real code and agent actions run **inside isolated cloud sandboxes** (E2B);
  the control plane itself does not execute agent code.
- GitHub credentials are **never written into sandboxes**: they are injected at
  the HTTP layer by the sandbox provider's network rules (token stays in E2B
  secrets), so a compromised sandbox cannot exfiltrate the real token.
- Stop-the-line behaviors: if you see a way to break the above (e.g. token
  leaking into a sandbox, sandbox escaping to the host), report it even if you
  cannot reproduce a full exploit.

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| latest stable | ✅ |
| older | ❌ (upgrade to latest) |

We recommend running the latest tagged release; the repo only guarantees the
latest version.