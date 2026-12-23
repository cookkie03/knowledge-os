# 19. Public access to the MCP server with OAuth

Date: 2026-12-23
Status: Proposed. Issue #19. Off by default; nothing is published by this change.

## Context

The MCP server listens on loopback and is reached through `tailscale serve`, where the tailnet is the access control.
Hosted assistants cannot join a tailnet. Tailscale Funnel would let them in, but it lets in everyone: the server's own
login becomes the only control, in front of tools that read everything and write facts. ADR 1 removed an earlier
620-line authorization server; the MCP library now has one built in.

## Threat model

Protected: the content of the knowledge base, and the integrity of the facts, which later steer other agents.

| Attacker | Answer |
|---|---|
| Anyone on the internet calls the tools | Every MCP request needs a valid bearer token |
| Guesses the password | Generated password, scrypt, 10 attempts per address and 50 in all per 15 minutes |
| Registers a client that sends the code to itself | Callback addresses must be, exactly, on the owner's list |
| Steals a code | PKCE S256, 60 seconds, one attempt; a second use ends the grant |
| Steals an access token | Ends after 15 minutes, or at the next refresh |
| Steals a refresh token | Replaced at each use; using an old one ends the grant for thief and owner alike |
| Brings a token of another service | Tokens are random and local, and bound to `public.url` |
| Reads the token file or a copy of it | Only SHA-256 hashes of 256-bit secrets, mode 0600 |
| Attacks the login page | No cookie or session, escaped names, strict CSP, no framing, Host and Origin checks |
| Floods the server | Limits on rate, body size and memory; strangers never cause a write of the token file |

Accepted risks:

- **An approved client can do everything the tools can**, including storing a "confirmed" fact. There are no per-client
  permissions. The audit log shows it afterwards.
- **Phishing.** Someone can start a login at a listed service and send the owner the link. If the owner types the
  password and that service does not tie the login to its own session, the attacker's account is connected. The page says
  to continue only for a connection started just now.
- **Many addresses together can block new logins** for as long as they try. Connected clients go on working.
- **A client that loses the reply to a refresh must log in again**: the server cannot tell it from a thief.
- Someone who controls the owner's user account on the machine already has the database.

## Decision

1. **`[public]` in the configuration, `enabled = false` by default.** It only affects `kos mcp` over HTTP. When off, that
   code is not loaded, and the server works without a login as before, except for point 10. stdio never needs a login.
2. **No public mode without a login.** The server does not start if the address is not `https`, or if the password hash
   or the callback list is missing, or if the token file is damaged or readable by others. It still binds to loopback only.
3. **While on, every HTTP request needs the login**, from the tailnet and from this machine too. One rule is easier to
   trust than telling callers apart by headers a proxy sets.
4. **The MCP library does the protocol** (`auth_server_provider` of version 2.3): endpoints, metadata, PKCE, bearer and
   audience checks. We write the storage behind it, the login page, the limits and the audit log.
5. **One owner, one password, one scope.** The configuration holds a scrypt hash, so no secret is stored in clear and no
   new command is needed to set it.
6. **Clients register themselves, without a secret.** The library compares client secrets in clear, so keeping one would
   mean storing it. PKCE and the callback list do that job. Registrations stay in memory until the owner approves them.
7. **Tokens** are random, not signed: access 15 minutes (60 at most), refresh 30 days without use (90 at most). They live
   in `<data_dir>/public-access.json`, written with `mkstemp` and `os.replace` under a lock, and read at every request:
   deleting the file disconnects everyone at once. Changing the password does the same after a restart.
8. **Audit log.** `public-audit.log` records approvals, revocations and writes: time, tool, action, client, fact number.
   Never arguments, text or tokens. The line is written before the change, and if it cannot be written the tool does not
   run. It is not rotated, so a client cannot push out its own traces. Refused logins go to a separate, rotated file,
   because strangers can fill it.
9. **`kos` never runs `tailscale`** (as in ADR 5). The user guide has the steps. Turning off starts with Funnel: with the
   login gone first, the address would be open.
10. **While off, requests that came through Funnel get 403**, recognised by the `Tailscale-Funnel-Request` header, with
    the check the dashboard uses (ADR 5, `funnel.py`). Requests from this machine and from `tailscale serve` pass as
    before. This catches a mistaken `tailscale funnel`, and a wrong order when turning public mode off. It is a safety
    net, not a login: Tailscale adds the header only when it forwards HTTP, so a raw TCP Funnel (`--tcp` or
    `--tls-terminated-tcp`) is not recognised.

## Rejected

- **Our own protocol code**: what ADR 1 removed. More code in the most sensitive place.
- **An external identity provider**: a third party in the path of a local-first tool, and an account to keep.
- **A fixed bearer token**: hosted clients expect OAuth, and it would be long-lived.
- **Signed tokens (JWT)**: they cannot be revoked without the same file, and add a signing key to protect.
- **Tables in the database**: a change of the frozen schema, and tokens would travel in backups.
- **A grace period for old refresh tokens**: fewer repeated logins, but a thief gets the same period.
- **Any `localhost` port as callback**: convenient, but the check would no longer be exact. Claude Code can fix its port.
- **Funnel for the dashboard**: still excluded by ADR 5.

## Consequences

- Seven small modules in `agents/public/`, no new dependency, no change to schema, tools or commands.
- The code relies on two details of the library: `register_client` may change the client it receives, and `/revoke`
  wants an (empty) `client_secret` even from clients without one. Tests cover both.
- **Not tried with a real Funnel**: neither the login nor the refusal of point 10. The tests send the headers Tailscale
  adds. The user guide has a check to run before relying on it.
- Disconnecting one client needs editing the file by hand. The smallest addition would be one command, `kos public`,
  with `clients`, `revoke <client>` and `password`. It needs the owner's approval.
