# 5. Dashboard network boundary: loopback bind, tailnet through `tailscale serve`

Date: 2026-12-14
Status: Accepted.

## Context

The owner wants to open the dashboard from any device on their tailnet with
little effort. Issue #36 forbids remote access without an explicitly designed
security boundary. The MCP server already binds to loopback and is published to
the tailnet with `tailscale serve`.

## Decision

1. **The server binds only to a loopback address.** `kos dashboard` refuses any
   other `--host`, as `kos mcp` does. It never listens on a LAN or public
   interface.
2. **Tailnet access goes through `tailscale serve`, never `tailscale funnel`.**
   The owner runs once
   `tailscale serve --bg --https=8744 http://127.0.0.1:8744`; the setting
   survives reboots. `kos` never runs `tailscale` itself: no hidden network
   side effects. The user guide documents the command and `kos doctor` checks
   that the dashboard answers.
3. **Requests forwarded by Funnel are refused**: any request carrying the
   `Tailscale-Funnel-Request` header gets 403, so a later Funnel mistake does
   not publish the page.
4. **Host header allowlist** against DNS rebinding: only `localhost`,
   `127.0.0.1` and the host names listed in `[dashboard] allowed_hosts` of the
   configuration (the machine's tailnet name) are accepted. The real name lives
   in the owner's configuration, never in the repository.
5. **No login.** The tailnet is the authentication boundary. An optional
   `[dashboard] allowed_logins` list, empty by default, restricts access to the
   `Tailscale-User-Login` values given; it is not mandatory, not even for
   actions.
6. **Anti-forgery on every POST**, which is not authentication but stops other
   web pages open in the owner's browser from sending actions: the `Origin`
   header must match an accepted host and the request must carry the CSRF
   token embedded in the page.

## Consequences

- Anyone on the owner's tailnet who can reach the machine can use the
  dashboard, including its actions. The tailnet ACL is the control.
- A local process on the machine can reach `127.0.0.1:8744` directly and forge
  `Tailscale-*` headers; this is accepted, because local users can already read
  the database file.
- Exposing the dashboard to anyone outside the tailnet needs a new ADR with real
  authentication.
