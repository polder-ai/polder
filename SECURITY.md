# Security policy

Polder exists to keep sensitive data on infrastructure its operators control, so we take security
reports seriously.

## Supported versions

Polder is in beta. Until v1.0.0, only the latest release and the `main` branch receive
security fixes.

| Version | Supported |
|---|---|
| latest `0.x` release (0.1.0-beta.3) | ✅ |
| `main` | ✅ |
| older releases | ❌ |

## Reporting a vulnerability

**Please do not report security vulnerabilities through public issues, discussions, or pull
requests.**

Report them privately through GitHub's private vulnerability reporting:
[**Report a vulnerability**](https://github.com/polder-ai/polder/security/advisories/new).

Please include:

- The component and version or commit
- A description of the issue and its impact
- Steps to reproduce, or a proof of concept
- Any suggested mitigation

We will acknowledge your report within **5 business days** and keep you informed as we work on a
fix. We follow coordinated disclosure: once a fix is released, we publish a GitHub Security
Advisory and credit you unless you prefer to remain anonymous.

## Scope

In scope:

- Code in this repository: SDK, agents, services, apps, deployment templates, CI workflows
- Data leaving the host unexpectedly (network calls, telemetry, model downloads at runtime)
- Prompt injection that leads to data exfiltration or privilege escalation
- Authentication, authorization, and audit bypasses

Out of scope:

- Vulnerabilities in third-party models, runtimes (llama.cpp, Ollama), or dependencies.
  Please report those upstream. Tell us too if Polder's defaults make them worse.
- Deployments that deliberately disable the documented safeguards (for example, binding a
  loopback-only service to a public interface)

## Security principles

These are design commitments. A deviation is a bug:

- Services bind to loopback by default. Network exposure requires TLS and authentication.
- No telemetry and no runtime downloads. Models are fetched explicitly and verified by checksum.
- Secrets are `${ENV_VAR}` references in config, never literal values in files.
- External LLM providers are opt-in, disabled by default, and isolated from local data paths.
