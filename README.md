# Obsidian MCP

Self-hosted Obsidian access over stdio or authenticated Streamable HTTP. The
packaged deterministic keeper performs every vault mutation. Neither a Claude
plugin nor the private llm-tools harness is required. The host running the server
needs filesystem access to the vault; remote clients do not.

This server was extracted from `packages/mcp-server` in
[`nhangen/claude-obsidian-plugin` at `76df3151104e37f409589fcda7ff3da65cc8c0d8`](https://github.com/nhangen/claude-obsidian-plugin/tree/76df3151104e37f409589fcda7ff3da65cc8c0d8/packages/mcp-server),
with fresh repository history and the original MIT notice. The private
`@claude-obsidian/mcp-server` package became `@nhangen/obsidian-mcp`. It keeps
the `claude-obsidian-mcp` launchers and the protocol contract. Version `0.2.5`
is the first npm release.

## Start here

Use **local stdio** when your MCP app and vault are on the same machine.
Install only the npm server. The app starts it for you.
Use **Streamable HTTP and the portable client** when the app and vault are on
different machines. Start the HTTP server on the vault machine and install the
portable client on the app machine. You don't need an Obsidian plugin for either.

- [Local server and app setup](#install-from-npm)
- [HTTP server and portable client quickstart](#http-server-and-portable-client-quickstart)
- [Troubleshooting](#troubleshooting)
- [Build from source](#build-and-configure)

Use macOS, Linux, or a Linux shell under WSL. For WSL, run the MCP app and the
server or client launcher inside WSL so they share paths and executable lookup.
Use Node.js 24 LTS with npm, Bash, Git, and standard Unix tools. The HTTP demo
uses OpenSSL. The portable client also needs Python 3.11+ and the download steps use `curl`, `tar`, and
`shasum` or `sha256sum`. Check that `node --version`, `npm --version` and, for
the portable client, `python3 --version` work in your shell.

## Install from npm

The published server is [`@nhangen/obsidian-mcp@0.2.5`](https://www.npmjs.com/package/@nhangen/obsidian-mcp/v/0.2.5).
You don't need to clone the repo. Use the absolute path to your vault directory,
not to its `.obsidian` subdirectory. Pick the instructions for your app.

Install into a user-owned directory (no `sudo` or global npm setup needed):

```bash
server_prefix="$HOME/.local/share/obsidian-mcp-server"
npm install --prefix "$server_prefix" @nhangen/obsidian-mcp@0.2.5
server_bin="$server_prefix/node_modules/.bin/obsidian-mcp"
"$server_bin" --help
```

To register a read-only server in Claude Code or Codex, first replace the vault
path. Keep the quotes if your path contains spaces.

```bash
# Claude Code
claude mcp add -s user obsidian -- "$server_bin" --vault "/absolute/path/to/vault" --read
claude mcp list

# Codex CLI
codex mcp add obsidian -- "$server_bin" --vault "/absolute/path/to/vault" --read
codex mcp list
```

For Claude Desktop, open **Settings → Developer → Edit Config**, merge the
entry below into your existing settings, then fully quit and reopen the app.
Other apps using an `mcpServers` JSON config can use the same entry. Set
`command` to the absolute path printed by `command -v node` and the first
argument to the value of `$server_bin`. JSON paths do not expand `$HOME` or `~`.
For OpenCode, use the [local configuration example](integrations/opencode/README.md#local-stdio-server-npm-package).

```json
{
  "mcpServers": {
    "obsidian": {
      "command": "/absolute/path/to/node",
      "args": ["/absolute/path/to/obsidian-mcp-server/node_modules/.bin/obsidian-mcp", "--vault", "/absolute/path/to/vault", "--read"]
    }
  }
}
```

Open a new app session and ask it to call `obsidian_find_notes` with a word in
the title of a note you know exists. A matching vault-relative path verifies
that the app can read the vault. An MCP registration listed by the app alone
doesn't prove it can connect.

To enable saving later, replace `--read` with `--write --daily-path Daily/`
and substitute your vault-relative daily notes folder if it differs. A separate
`obsidian-write` entry from an earlier setup, or a project's own `obsidian`
entry that uses `--write`, can still write. Remove or change those if you want
writing off. `obsidian_commit_meta` answers only for repositories under a
`--repo-root <absolute path>` (repeatable) or `MCP_REPOSITORY_ROOTS`. The tour
doesn't set either.
With `--write`, the server also offers
`obsidian_keeper_save` and `obsidian_daily_append`. To change an existing Claude
Code entry, run the tour again and let it replace the entry, or run
`claude mcp remove obsidian -s user` and add it again.

### Optional setup tour

Run `"$server_bin" --tour` interactively if you want help finding
a vault or generating a Claude Code or Desktop entry. Select only the apps you
want to configure. At the writing prompt, enter `n` for read-only access.
Pressing Enter there enables writing.

### Update

Install the desired npm version into the same `$server_prefix` directory, then
restart the app. The launcher path stays the same. For entries created by the
tour, run it again if the configured Node path has changed, and reselect your
vault and write setting.

### Uninstall

- Claude Code: `claude mcp remove obsidian -s user`. Also remove any
  `obsidian-write` entry that an earlier setup left
  (`claude mcp remove obsidian-write`), and any project entry
  (`claude mcp remove obsidian -s local`, run in that folder). In each project
  folder where you set up Obsidian, `claude mcp list` should then show no
  `obsidian` or `obsidian-write` entry.
- Claude Desktop: delete `mcpServers.obsidian` (and `mcpServers.obsidian-write`,
  if present) from `claude_desktop_config.json`,
  then restart the app. The file is in `~/Library/Application Support/Claude/` on
  macOS, `%APPDATA%\Claude\` on Windows, and `~/.config/Claude/` (or `$XDG_CONFIG_HOME/Claude/`) on Linux.
- Remove the package after removing its app entries with
  `npm uninstall --prefix "$HOME/.local/share/obsidian-mcp-server" @nhangen/obsidian-mcp`.
- Codex and OpenCode: see their guides under
  [`integrations`](https://github.com/nhangen/obsidian-mcp/tree/master/integrations).

The tour saves backups (`.bak` and `.replaced-*.bak`) beside the config file,
or beside the outermost symlink when the config path passes through one. If the
tour cannot verify a backup location outside the linked target directory, it
keeps the existing config. The tour creates backups with owner-only permissions
because they can contain MCP `env` secrets. Delete them when you no longer need
them. These steps don't touch your vault.

## HTTP server and portable client quickstart

Try both components on one machine with a disposable vault before deploying
across machines. This publishes no listener beyond loopback and uses a
short-lived read-only token. Use a Bash or zsh terminal. Run each block in the
same shell, in order.

### 1. Start the published HTTP server

```bash
demo="$(mktemp -d /tmp/obsidian-mcp-demo.XXXXXXXX)"
chmod 700 "$demo"
mkdir -p "$demo/vault/Daily"
printf '# Welcome\n\nObsidian MCP setup check.\n' > "$demo/vault/Welcome.md"
printf '%s\n' '---' "vault_path: $demo/vault" 'daily_path: Daily/' '---' > "$demo/obsidian.local.md"

npm install --prefix "$demo/server" @nhangen/obsidian-mcp@0.2.5
export OBSIDIAN_LOCAL_MD="$demo/obsidian.local.md"
export MCP_HTTP_BIND=127.0.0.1 MCP_HTTP_PORT=3391
export MCP_HTTP_JWT_SECRET="$(openssl rand -hex 32)"
export MCP_HTTP_JWT_ISSUER="obsidian-mcp-demo" MCP_HTTP_JWT_AUDIENCE="obsidian-mcp"
export MCP_HTTP_ALLOWED_HOSTS="127.0.0.1"
export MCP_HTTP_ALLOWED_ORIGINS="http://127.0.0.1:$MCP_HTTP_PORT"

"$demo/server/node_modules/.bin/claude-obsidian-mcp-http" > "$demo/server.log" 2>&1 &
server_pid=$!
```

Look for `mcp-http-listening` in `$demo/server.log` before continuing. If the
port is in use, change `MCP_HTTP_PORT` and update the allowed origin to match,
then restart the command. Generate the token on the server machine. After
issuing it, the commands below clear the secret from this shell. Only the
scoped token goes to the client. If the demo token expires or you need to
restart the demo after clearing the secret, remove the demo registration, stop
the old server if it is running, and repeat step 1 to generate a new secret
and token. Reuse the verified client install in step 3.

```bash
(umask 077
node --input-type=module > "$demo/read.jwt" <<'JS'
import { createHmac } from "node:crypto";
const { MCP_HTTP_JWT_SECRET: secret, MCP_HTTP_JWT_ISSUER: iss,
        MCP_HTTP_JWT_AUDIENCE: aud } = process.env;
const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
const payload = encode({ iss, aud, sub: "demo-reader", scope: "vault:read",
  exp: Math.floor(Date.now() / 1000) + 3600 });
const message = encode({ alg: "HS256", typ: "JWT" }) + "." + payload;
console.log(message + "." + createHmac("sha256", secret).update(message).digest("base64url"));
JS
)
unset MCP_HTTP_JWT_SECRET
```

### 2. Install the published portable client

Download from the [client release](https://github.com/nhangen/obsidian-mcp/releases/tag/client-v0.3.12)
on the machine running your MCP app. Use the installer and checksum manifest
from the same HTTPS release page, not from inside the archive being verified.

```bash
downloads="$(mktemp -d /tmp/obsidian-mcp-client.XXXXXXXX)"
release=https://github.com/nhangen/obsidian-mcp/releases/download/client-v0.3.12
for asset in obsidian-mcp-client.tgz obsidian-mcp-client-install obsidian-mcp-client.release.json obsidian-mcp-client.sha256; do
  curl -fSLo "$downloads/$asset" "$release/$asset" || { echo "Download failed: $asset" >&2; break; }
done
(
  cd "$downloads" || exit 1
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -c obsidian-mcp-client.sha256
  else
    sha256sum -c obsidian-mcp-client.sha256
  fi &&
  tar -xzf obsidian-mcp-client.tgz &&
  python3 obsidian-mcp-client-install --bundle obsidian-mcp-client \
    --release-sha256 "$(awk '$2 == "obsidian-mcp-client.release.json" {print $1}' obsidian-mcp-client.sha256)" \
    --prefix "$downloads/install"
)
```

All three checksum entries should report `OK`. For a permanent install, omit
`--prefix` and use `$HOME/.local/share/obsidian-mcp-client` in place of
`$downloads/install` below. Installation does not register tools, turn on
hooks, or replace an existing writer.

### 3. Register the client and verify a real read

Pick **one** of these commands using an installed and signed-in MCP app.
Both use a separate server name so they don't replace an existing `obsidian`
entry. The absolute path to the token file is stored, not the token itself.

```bash
# Codex CLI
codex mcp add obsidian-demo \
  --env "OBSIDIAN_MCP_READ_ENDPOINT=http://127.0.0.1:$MCP_HTTP_PORT/mcp" \
  --env OBSIDIAN_MCP_ALLOW_HTTP=1 \
  --env OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file \
  --env "OBSIDIAN_MCP_READ_TOKEN_FILE=$demo/read.jwt" \
  -- "$downloads/install/current/bin/obsidian-mcp-read"

# Claude Code
claude mcp add -s user obsidian-demo \
  -e "OBSIDIAN_MCP_READ_ENDPOINT=http://127.0.0.1:$MCP_HTTP_PORT/mcp" \
  -e OBSIDIAN_MCP_ALLOW_HTTP=1 \
  -e OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file \
  -e "OBSIDIAN_MCP_READ_TOKEN_FILE=$demo/read.jwt" \
  -- "$downloads/install/current/bin/obsidian-mcp-read"
```

In a new app session, ask it to call `obsidian_find_notes` on `obsidian-demo`
with the query `Welcome`. Expect `Welcome.md` in the result. The read token
should not expose any save or append tools. See the host guides for
[Codex](integrations/codex/README.md), [Claude Code](integrations/claude/README.md),
and [OpenCode](integrations/opencode/README.md) for persistent configuration.

When done, remove the entry with `codex mcp remove obsidian-demo` or
`claude mcp remove obsidian-demo -s user`, stop the demo server with
`kill "$server_pid"`, and delete the disposable directories after checking
their paths. Unset the `MCP_HTTP_*` and `OBSIDIAN_LOCAL_MD` variables set above,
or close the demo shell.

### Move to a remote vault

On the vault host, replace the demo config with the real vault path and use a
persistent, permission-restricted service configuration. Keep the service on
loopback behind a TLS reverse proxy as shown in [self-hosting](#self-host-deployment-and-service-management).
If the endpoint is `https://mcp.example.com/mcp`, allow
`https://mcp.example.com` as an exact Origin and allow `mcp.example.com` as a
Host if the proxy forwards that Host. Issue a fresh token with the real
server's issuer and audience. Transfer only the token over a secure channel,
keep it in a user-owned non-symlink file with mode `0600`, and point the
client at the HTTPS URL and that local file. In the host registration from
step 3, use these values in place of the demo settings and omit the
`OBSIDIAN_MCP_ALLOW_HTTP` line.

```text
OBSIDIAN_MCP_READ_ENDPOINT=https://mcp.example.com/mcp
OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file
OBSIDIAN_MCP_READ_TOKEN_FILE=/absolute/private/path/read.jwt
```

Run `chmod 600 /absolute/private/path/read.jwt` as the app user after copying
the token. Restart the app and search for a known note in the remote vault.
The client doesn't need filesystem access to that vault.

For optional writes, issue a separate token with `scope: "vault:write"` and
register `obsidian-mcp-write` using the corresponding `OBSIDIAN_MCP_WRITE_*`
settings. Don't give the read entry the write token. HTTP writes require a
stable [idempotency key](#write-contract) for each intended change.

### Renew an access token

Tokens stop working at their expiration time. In a token's last seven days the
server asks the assistant, at the start of each connection, to tell you when it
expires. Read and write tokens issued together also expire together, so renew
both.

`obsidian-mcp-renew-token` runs on the server machine with the server's
`MCP_HTTP_JWT_*` settings. It reads the current token on standard input, checks
that this server issued it, and writes a replacement with the same subject and
scopes. It accepts an expired token, refuses one that was never usable, and
never displays a token on a terminal. Replacements last 30 days; pass `--days` with a value from 1 to 365 to change
that. Server 0.2.9 or later includes the command.

Run these steps in Bash on the machine with your MCP app. They keep the current
token unless the server accepts the new one. Connect with an SSH account that
can read the server's environment file, and change the paths and endpoint to
match yours:

```bash
(
  set -eu
  umask 077
  token=/absolute/private/path/read.jwt
  trap 'rm -f "$token.new"' EXIT
  ssh mcp-host 'set -a; . /etc/obsidian-mcp/server.env; set +a
    node /opt/obsidian-mcp/current/dist/renew-token.mjs' < "$token" > "$token.new"
  new="$(cat "$token.new")"
  [[ "$new" =~ ^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$ ]] || exit 1
  printf 'Authorization: Bearer %s\n' "$new" | curl -fsS -o /dev/null -H @- \
    -H 'Origin: https://mcp.example.com' -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"renewal-check","version":"1"}}}' \
    https://mcp.example.com/mcp
  mv "$token.new" "$token"
  echo "Token renewed."
)
```

If you installed the package with npm so that its commands are on the server's
`PATH`, run `obsidian-mcp-renew-token` instead of the `node` command.

Then reconnect the MCP client or restart its app. A running client keeps the
token it started with. Renewing does not revoke the previous token, which works
until its own expiration time. To revoke every token, change
`MCP_HTTP_JWT_SECRET` and issue new ones.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `command not found`, `ENOENT`, or a subprocess closes immediately | Verify the runtime versions above. GUI apps may not inherit your shell's `PATH`. For Claude Desktop use the absolute Node and installed launcher paths above. For old entries that use `npx`, switch to the installed launcher, especially when starting the app from the source checkout. For the portable client, use the absolute launcher path and provide a host `PATH` containing Node and Python. |
| Local server opens the setup tour instead of serving MCP | Register it in the app with `--vault` or `--serve`. A bare interactive launch is the setup tour. |
| Vault not found, configuration invalid, or no search results | Use an absolute vault directory readable by the server user. For HTTP, set `OBSIDIAN_LOCAL_MD` to the private config file, not the vault directory. Check the target note is a readable `.md` file within that vault. Writes need filesystem permission and daily operations need a valid vault-relative `daily_path`. |
| Checksum, bundle, or installer fails | Re-download all four matching assets into a new directory. Verify before extracting. Do not reuse a partly extracted bundle or overwrite a tampered installed release. |
| Client exits 64 or reports `invalid configuration` | Check the exact endpoint including `/mcp`, the matching `READ` or `WRITE` settings, a readable owner-only token file (`0400` or `0600`, no symlink), and the runtime paths. Plain HTTP requires an explicit opt-in and is not for public endpoints. |
| Connection refused or `EADDRINUSE` | Read the HTTP server log. Confirm the server is listening, the app uses the correct URL and port, and the proxy can reach the loopback listener. |
| `Access token expired at …` or `TOKEN_EXPIRED` | The access token ran out. Retrying doesn't help. [Renew the token](#renew-an-access-token), then reconnect the MCP client. |
| `Dynamic Client Registration rejected (HTTP 404)` without an expiration time | The client's access token is missing or invalid. If the message doesn't mention fixed access tokens, the server is older than 0.2.9 or the proxy doesn't forward `/register`, and the token may have expired. |
| HTTP 401, 403, or 404 | For 401 check the token's expiration, signature, exact issuer, and audience. For 403 check the scope, forwarded Host, and exact Origin including scheme and any nondefault port. A 404 can mean a wrong path or expired session. Reconnect before retrying reads and verify the receipt before retrying a write. |
| No write tools | The read profile is intentional. Enable `--write` locally or configure a separate write-scoped client remotely. Restart the host after editing its registration. |
| Saving works but automatic capture doesn't | A tools connection does not install capture hooks. Follow the relevant host guide only if you want capture and keep the current writer until you verify the new route. |

## Server and plugin client

There are three separate pieces:

- **This npm package** is the server. With the setup above, it runs locally over
  stdio on the machine that holds the vault, for Claude Code, Claude Desktop, or
  another MCP client. It provides tools only, with no automatic commit or session
  capture.
- **The portable client** ([`packages/client`](https://github.com/nhangen/obsidian-mcp/blob/master/packages/client/README.md)) isn't
  in the npm package. It's for machines without the vault: its launchers connect
  to a self-hosted HTTP server, and it adds optional capture. It pins its own
  server release (see below).
- **The cross-app [Obsidian plugin](https://github.com/nhangen/claude-obsidian-plugin)**
  is the user-facing client for supported hosts, including Claude Code and Codex.

None of these needs the private llm-tools harness. If you already use the plugin,
adding this server doesn't by itself move the plugin's saving to it. The plugin
can keep saving to its own local vault.

Unified plugin onboarding is still tracked in
[plugin #254](https://github.com/nhangen/claude-obsidian-plugin/issues/254).
Current host capabilities differ: Claude plugin hooks can delegate to this
runtime after an explicit writer handoff; the packaged Codex plugin currently
provides legacy commit capture, while native MCP capture requires a separately
configured and verified profile. Direct OpenCode connections support MCP tools,
not automatic capture parity. Model choice does not add missing host hooks.
These boundaries must not be mistaken for completed cross-host onboarding.

### Optional administrator-managed hooks

Codex can trust administrator-managed hooks through system requirements or MDM
instead of asking each user to trust plugin hooks. The public runtime includes an
offline deployment exporter for reviewing this option. It is **preparatory, not
an installer**: it neither edits system policy nor activates capture. See the
[Codex managed-deployment boundary](https://github.com/nhangen/obsidian-mcp/blob/master/integrations/codex/README.md#administrator-managed-deployment-preview).

Normal setup-once Codex capture, an explicit managed mode without duplicate local
handlers, protected executable dependencies, and an ownership-safe install,
upgrade, and uninstall remain separate acceptance gates. The exporter does not
complete plugin #254 or establish managed-host acceptance.

The server is usable through standard MCP without the plugin.

## Shared runtime for integrations

The standalone server release is [mcp-v0.2.10](https://github.com/nhangen/obsidian-mcp/releases/tag/mcp-v0.2.10).
The portable client pins that release.
The public portable client source is in [`packages/client`](https://github.com/nhangen/obsidian-mcp/blob/master/packages/client/README.md),
including the pinned bridge, lifecycle installer, optional isolated Codex capture,
attached user-wide Codex capture state, and an explicit Claude plugin attachment
API. The public runtime requires no
private llm-tools harness. Attachment preserves existing host settings and does
not activate writers; the plugin separately owns migration and admission gates.
Attached Claude commit capture uses canonical MCP arguments directly, with bounded
Pre-hook preparation and immutable retries. It needs no Bash stdin helper grant;
existing MCP tool authorization and recovery checks still apply.
Claude attach can snapshot a private exact-repository commit route map once with
`--commit-routes /absolute/private/routes.json`; user-scope children inherit it.
See [commit route policy](https://github.com/nhangen/obsidian-mcp/blob/master/packages/client/README.md#commit-route-policy) for the
bounded format, frozen-target behavior, and host limits.
Explicit attached Claude profiles can opt into `--project-mode directory` for
session-only non-Git workspaces. Git remains the default and is required for
commit capture. See the [directory-profile boundary](https://github.com/nhangen/obsidian-mcp/blob/master/packages/client/README.md#explicit-directory-session-profiles);
this source support does not establish whole-host acceptance.

The attached Codex API routes newly opened Git and non-Git workspaces from one
private user profile without creating workspace configuration. It does not
register hooks, alter normal Codex settings, trust hooks, or activate a writer.
See [attached Codex capture](https://github.com/nhangen/obsidian-mcp/blob/master/packages/client/README.md#attached-user-wide-codex-capture-api).
Normal plugin activation and administrator-managed deployment remain separate.

From a trusted checkout, with Python 3.11+ and Node.js 22+:

```bash
npm ci && npm run build
python3 scripts/pack-obsidian-mcp-client.py --output /absolute/new/client-bundle
python3 /absolute/new/client-bundle/bin/obsidian-mcp-client-install \
  --bundle /absolute/new/client-bundle --release-sha256 <trusted-printed-digest>
```

The packer requires an output outside the repository and prints the release
inventory digest. Use the installer and digest from the trusted checkout or CI
artifact, not from an unauthenticated bundle. Host setup guides are under
[`integrations/codex`](https://github.com/nhangen/obsidian-mcp/blob/master/integrations/codex/README.md),
[`integrations/claude`](https://github.com/nhangen/obsidian-mcp/blob/master/integrations/claude/README.md) and
[`integrations/opencode`](https://github.com/nhangen/obsidian-mcp/blob/master/integrations/opencode/README.md). Setup is explicit;
installation does not change credentials, hooks, host settings or writer ownership.
Automatic-capture host acceptance remains tracked in
[issue #2](https://github.com/nhangen/obsidian-mcp/issues/2). Fixture tests are not
evidence that an installed host delivered its hooks or persisted a real session.

## Build and configure

Use Node.js 22 or newer, npm, Bash, Git, and standard Unix
utilities including awk, sed, find, grep, and tar. Windows hosts need a compatible
Unix environment such as WSL. Run from this repository's root:

```bash
git clone https://github.com/nhangen/obsidian-mcp.git
cd obsidian-mcp
npm ci
npm test
```

`npm test` builds the runnable package into `dist/` before testing it. To start
the source build as a local stdio server, configure your MCP app to run
`node /absolute/path/to/obsidian-mcp/dist/stdio.mjs --vault /absolute/path/to/vault --read`.
Do not expect a URL or a prompt from the stdio process.

For a file-based setup (required for HTTP), create a private config outside
the checkout, replacing the vault path and taxonomy with your own folders:

```markdown
---
vault_path: /absolute/path/to/vault
daily_path: Daily/
---

## Project Taxonomy

| Domain | Vault path | Precedence | Notes |
|--------|------------|------------|-------|
| Development | Projects/Development/ | 10 | Code and engineering |
```

Keep this config private and set `OBSIDIAN_LOCAL_MD` explicitly on every server
host. Set `MCP_REPOSITORY_ROOTS` explicitly if repository metadata is needed;
do not rely on source-checkout defaults. No scheduler or automatic session saver
is installed by these commands.

The build emits the runnable package into `dist/` and copies the
canonical deterministic config and commit-metadata helpers into that package
output. The package exposes `claude-obsidian-mcp` for stdio and
`claude-obsidian-mcp-http` for authenticated Streamable HTTP, and
`obsidian-mcp-renew-token` for [token renewal](#renew-an-access-token). All three
resolve their implementation from the installed package, independent of the
caller's working directory.

An installed package can be configured in a stdio MCP client with the stable
launcher and explicit configuration boundaries:

```json
{
  "mcpServers": {
    "obsidian": {
      "command": "claude-obsidian-mcp",
      "env": {
        "OBSIDIAN_LOCAL_MD": "/absolute/path/to/obsidian.local.md",
        "MCP_REPOSITORY_ROOTS": "/absolute/path/to/repository"
      }
    }
  }
}
```

The bare command needs a global install
(`npm install -g @nhangen/obsidian-mcp`). A full path to a global or local
install also works. GUI
clients such as Claude Desktop might not inherit your shell `PATH`, so use the
full path that `command -v claude-obsidian-mcp` prints. The launcher also needs
to find `node`. If the client can't, use the setup tour, which records Node's full
path. The [example manifests](https://github.com/nhangen/obsidian-mcp/tree/master/examples/manifests) use `/absolute/path/to/` as a
placeholder. Replace each placeholder path before you import one.

The client invokes the package command rather than a file inside the package;
configuration and repository authorization remain explicit environment values.
Installed packages authorize no repository roots when `MCP_REPOSITORY_ROOTS`
is omitted. Multiple roots use the platform path delimiter.

Alternatively, the stdio server accepts `--vault <path>` (alias `-v <path>`) directly as a command-line argument for config-free local setups:

```json
{
  "mcpServers": {
    "obsidian": {
      "command": "claude-obsidian-mcp",
      "args": [
        "--vault", "/absolute/path/to/vault"
      ]
    }
  }
}
```

### Guided tour and interactive setup

Running the package binary directly in an interactive terminal (with TTY stdin/stdout and no server arguments):

```bash
obsidian-mcp
```

(or `obsidian-mcp --tour` from anywhere) launches an interactive setup tour that auto-discovers Obsidian vaults from the native `obsidian.json` registry, detects daily notes folders, asks whether to enable writing (Enter means yes), and configures Claude Code, Claude Desktop, or both.

When spawned by an AI host (piped stdin/stdout) or invoked with `--serve`, `--vault`, `--daily-path`, `--repo-root`, `--write`, or `--read`, the binary immediately runs the headless stdio MCP server without human prompts.

CLI options supported by `obsidian-mcp` (and `claude-obsidian-mcp`):
- `-v, --vault <path>`: Absolute path to the Obsidian vault directory.
- `--daily-path <path>`: Relative path within the vault for daily notes (default: `Daily/`).
- `--repo-root <path>`: Allowed repository root for commit metadata (can be repeated or platform-delimited).
- `--write`: Enable the write tools. Overrides `MCP_STDIO_PROFILE`.
- `--read`: Disable the write tools. Overrides `MCP_STDIO_PROFILE`. You can't combine it with `--write`. With neither flag, `MCP_STDIO_PROFILE` applies.
- `--tour`: Explicitly launch the interactive guided setup tour.
- `--serve, --stdio`: Force headless stdio JSON-RPC server execution even in an interactive terminal.
- `-h, --help`: Show usage and exit.

Environment variables:
- `MCP_SERVE_STDIO=1`: Force headless stdio JSON-RPC execution, bypassing the interactive tour in PTY/terminal environments.
- `OBSIDIAN_LOCAL_MD`: When set, also selects headless server mode, since the vault comes from that config file.
- `MCP_STDIO_PROFILE`: Stdio authorization profile (`read` or `write`, default: `read`).

The stdio server defaults to the read profile, exposing only vault and
repository read tools. Pass `--write`, or set `MCP_STDIO_PROFILE=write`, as the
host-level policy authorization for trusted routine Obsidian writes. The write
profile provides the write tools. The supported client policy requires an
idempotency key for routine writes and does not require a per-write user
approval prompt. Unknown profile values fail closed, and requests outside the
configured path, scope, or recovery contract are rejected.

Authenticated Streamable HTTP uses stateful sessions at `/mcp` for the
compatibility revision `2025-11-25`:

```bash
MCP_HTTP_JWT_SECRET='<at least 32 bytes>' \
MCP_HTTP_JWT_ISSUER='https://issuer.example' \
MCP_HTTP_JWT_AUDIENCE='claude-obsidian' \
MCP_HTTP_ALLOWED_HOSTS='127.0.0.1,localhost' \
MCP_HTTP_ALLOWED_ORIGINS='https://client.example' \
npm run start:http
```

The HTTP server binds `127.0.0.1:3000` by default. Set `MCP_HTTP_BIND` and
`MCP_HTTP_PORT` explicitly when needed. Remote deployments must terminate TLS
in a trusted reverse proxy and restrict network access to the configured bind
address. Every request requires an HS256 bearer JWT with the exact configured
issuer and audience, a future `exp`, and a scope accepted by the requested
surface. Vault tools and resources require `vault:read`; repository metadata
requires `repo:read`; write tools require `vault:write`. `vault:admin` is
accepted for authentication but does not expose an additional MCP operation.
Query strings are rejected, so credentials cannot be supplied in URLs.

`MCP_HTTP_MAX_BODY_BYTES` and `MCP_HTTP_MAX_RESPONSE_BYTES` default to 1 MiB.
`MCP_HTTP_CONCURRENCY_LIMIT` defaults to 16, and
`MCP_HTTP_REQUEST_TIMEOUT_MS` defaults to 30000, and
`MCP_HTTP_SESSION_TTL_MS` defaults to 15 minutes. Host and Origin allowlists
are checked before authentication and before any MCP handler runs. POST carries
JSON-RPC, GET opens the session SSE stream, and DELETE closes the session. The
modern `2026-07-28` Streamable HTTP envelope remains planned because the pinned
stateful adapter does not classify modern envelopes; it is not advertised as
supported.

## Monitoring

The HTTP server writes one bounded `mcp-http-request` JSON event per request to
stderr. Events contain the HTTP status, duration, MCP method, tool name when
applicable, and sanitized JWT subject. They never contain bearer tokens,
request arguments, or vault content. `status` retains the legacy terminal status;
`terminal_status` makes that meaning explicit. `wire_status` is the status of
headers sent by the server, or null if no headers were sent (not proof of client
receipt). An SSE response can therefore have `wire_status: 200` and
`terminal_status: 408`. `terminal_reason` distinguishes `completed`, `http-error`,
`request-timeout`, `client-disconnect`, and other `request-aborted` outcomes.
`timeout_phase` is `body`, `transport`, or `response_stream` when a server deadline
fires, otherwise null. These fields diagnose the responsible boundary; they do
not identify the root cause of a slow tool or change deadlines/retry policy.
A Linux systemd deployment can run the packaged
`node monitor.mjs` command to perform an authenticated initialize handshake and
aggregate recent request counts, failures, tool calls, clients, stream counts,
and p95 request latency from the systemd journal. The p95 excludes long-lived
GET/SSE streams, which are reported separately. Set `MCP_MONITOR_URL`, the `MCP_HTTP_JWT_*` values,
and `MCP_MONITOR_EXPECTED_VERSION` in the monitor's environment. The command
writes an atomic state file and exits non-zero when the handshake, version
check, or journal read fails. This monitor requires `journalctl` and reads the
user service journal. Set `MCP_MONITOR_SERVICE` to the actual user unit name;
the default is `claude-obsidian-mcp.service`. It is not a macOS health checker
or a checker for the system-level service example below.

The server resolves `OBSIDIAN_LOCAL_MD` through the existing stable resolver.
The stdio entrypoint does not start an HTTP listener. In this
repository's source checkout, repository metadata access can default to the
checkout root. Always configure explicit roots for deployment. An
installed package never infers authorization from its install location or
working directory. Set the path-delimited `MCP_REPOSITORY_ROOTS` environment
variable to enable `obsidian_commit_meta` for explicit local repository roots.
The whole checkout must sit inside a root, so list the checkout itself or a
folder that contains it, not a folder within it.

The taxonomy resource returns only the project-taxonomy table. Tool arguments
are validated inside the handlers so invalid input uses the stable structured
error contract instead of leaking SDK validation text.

## Write contract

`obsidian_keeper_save` accepts `title`, `body`, required `resolved: true` and
`folder_hint` (the caller-resolved vault-relative target folder; `target` is
accepted as an alias for it), plus optional `type`,
`links`, and `session_link_date` (links the note from that day's daily note; needs a valid `daily_path`), plus optional
`date` (`YYYY-MM-DD`) and `tags` (up to 20 items, each at most 100 characters, with at least one ASCII letter or digit, and free of `,`, `[`, `]`, and control characters), plus optional `idempotency_key` and `request_id`.
`date` and `tags` are written to the note's frontmatter. Tags are stored lowercase, with
spaces and `_` turned into `-` and anything else outside `a-z0-9-` removed. A `date` or `tags`
key already in the body's frontmatter wins regardless of case, and the result's `warnings`
says so. When the body's frontmatter is not plain `key: value` lines closed by a bare `---`,
or sits below the block that `type` and `links` add, the body is stored as sent and `warnings` says the
values were not added. A save without `date` or `tags` stores its body as earlier releases did. This MCP adapter does not run
librarian routing or deduplication. Streamable HTTP
writes require `idempotency_key`; local stdio calls retain keyless compatibility.
`obsidian_daily_append` accepts `content`, optional `section`, `date` or
`target_path` (an exact vault-relative `.md` path to append to instead of the daily note; mutually exclusive with `date`),
`skip_if_hash` (a 7-64 character hexadecimal commit hash that must appear in the submitted `section` heading), and
`init_content` (up to 65536 characters written as the note's initial content, such as frontmatter, only when the target note does not exist yet; ignored for an existing note), plus the same request fields. An exact heading hash skips; a strict abbreviation/full-hash relation returns `CONFLICT` without writing because the vault cannot prove commit identity. Daily writes use the configured
`daily_path`, and results report the vault-relative path actually written. MCP
writes that use `daily_path` (daily appends without `target_path`, and `session_link_date`) fail with `CONFIG_INVALID` when it is absent or invalid; the
adapter never silently substitutes `Daily/`.

`daily_path` names a directory within the vault. Use `daily_path: "."` or
`--daily-path .` for daily notes at the vault root. Obsidian's Daily notes
plugin uses an empty or omitted folder to mean the vault root. The setup tour
explains that setting and suggests a subfolder since this server requires an
explicit path. Enter `.` in the tour to select the vault root.

Both tools return `status`, `request_id`, `idempotency_key`, `path`,
`affected_paths`, `warnings`, `recovery`, `error_code`, and `retryable`.
`committed` and `skipped` are successful. `conflict`, `partial`, and `failed`
return `isError=true`.

Commit-capture rollback is safe only after both the server/plugin and any copied
Git-hook runtime have this guard and emit full commit IDs. Pre-upgrade plugin
rollback remains unsupported.

Reuse an idempotency key only for the same payload. A repeated key and payload
returns `skipped`; a repeated key with different content returns
`IDEMPOTENCY_CONFLICT`, and `recovery.action` names the earlier note when it can.
To save the new content separately, send it with a new key. If the earlier save
is unfinished and this is the same save, resend it unchanged instead, with the
original date if it went to a daily note. After a retryable timeout,
cancellation, or partial result, inspect `affected_paths` and `recovery`, then
retry with the same key.

Finish pending saves with the keeper version that first wrote them before
upgrading. Older keepers with case-sensitive matching, including 0.2.6, could
add a lowercase `tags` or `date` alongside a mixed-case key in the body. A retry
with case-insensitive matching stages different bytes and reports a recovery
conflict if the older keeper already wrote that note.

Keyless ambiguous failures, including partial outcomes, are not automatically
retryable. Their recovery action requires manual verification of
`affected_paths` before any retry.
If `recovery.required` remains true, follow its action before changing the key
or editing affected files manually.

`obsidian_find_notes` reads the notes it covers again on each call. Notes over
4 MiB are skipped without a warning, even when the file name matches, but still
count toward the byte limit below. Pass the optional `folder` (a vault-relative
path such as `Projects/Example`; requires a server newer than 0.2.7) to search
one folder and its subfolders. Hidden folders, build folders such as
`node_modules`, and symlinks are never searched. A search that covers more than
`MCP_MAX_SCAN_ENTRIES` folders and notes (default 50000, maximum 1000000) or
`MCP_MAX_SCAN_BYTES` bytes of notes (default 268435456, maximum 4294967296)
fails with `SCAN_LIMIT`, and the message names the setting to raise. An invalid
value stops the server at startup. Over HTTP the search must also finish within
`MCP_HTTP_REQUEST_TIMEOUT_MS`, so on a slow disk prefer `folder` to a higher
limit.

Each write runs the keeper under a per-call-type subprocess cap:
`MCP_KEEPER_SAVE_TIMEOUT_MS` (default 25000) for `obsidian_keeper_save`, which
also reconciles the folder INDEX, `MCP_DAILY_APPEND_TIMEOUT_MS` (default 10000)
for `obsidian_daily_append`, and `MCP_COMMIT_META_TIMEOUT_MS` (default 5000)
for `obsidian_commit_meta`. Values are milliseconds between 100 and 600000; an
invalid value stops the server at startup. On the HTTP transport keep every
cap, plus the 500 ms the server allows a stopped subprocess to exit, below
`MCP_HTTP_REQUEST_TIMEOUT_MS`, whose maximum is 300000: a call that outlives
its HTTP request is cancelled with it and the client never sees the outcome.
The HTTP server prints an `mcp-http-warning` line at startup for each cap that
does not fit.

When a keeper save is stopped after the note itself was written (its cap, its
output limit, or the keeper exiting without a result), the result carries that
code (`SUBPROCESS_TIMEOUT`, for example) and its warnings and
`recovery.action` name the unfinished steps: `INDEX`, the daily Session Link
when `session_link_date` was sent, and, for a keyed save, the idempotency
record. Do not write the note again. If the save had an idempotency key, the
result is `partial` with `retryable: true`: retry with that key, after raising
`MCP_KEEPER_SAVE_TIMEOUT_MS` when the cap was the cause (the same cap would
stop the retry at the same step). Without a key the result is `failed` with
`retryable: false`; finish the named steps by hand. A request that is
cancelled after the note was written gets the same outcome inside the server,
but MCP sends no response to a cancelled request.

The `ask_vault_librarian` prompt is a bounded read-only MCP workflow over the
taxonomy, librarian, pending, and search-preview surfaces. It does not invoke
the existing librarian agent, whose query path may refresh INDEX links. The
`summarize_session` prompt accepts the transcript as an explicit argument and
returns the provider instructions for the existing `SKIP`-or-Markdown summary
contract, including configured routing, taxonomy, scoring thresholds, and
keeper outcome boundaries. It does not run a provider or persist the result;
persistence remains in the client-side shell workflow. Both prompts are exposed
to clients with `vault:read`. The admin-only `reorganize_vault` workflow remains
outside the MCP MVP until a separate policy and write contract exists.

The machine-readable contract is [`contract.json`](https://github.com/nhangen/obsidian-mcp/blob/master/contract.json). Its fixture
cases are in [`test/fixtures/contract-fixtures.json`](https://github.com/nhangen/obsidian-mcp/blob/master/test/fixtures/contract-fixtures.json)
and are checked by `test/contract.test.mjs`.

Admin prompts and legacy HTTP+SSE remain explicitly gated in the contract. Routine
writes are released behind the configured policy, the `vault:write` scope, and
authenticated HTTP idempotency.

## Release and installation contract

GitHub Actions runs ESLint and the server tests on Node 22 and 24 on Ubuntu and
macOS before building a release candidate. V8 coverage for `src/` must meet 90%
of lines, 80% of branches, and 90% of functions. Run the same checks locally with
`npm run lint` and `npm run test:coverage`.

A pushed `mcp-vVERSION` tag must match the package version exactly. The workflow
retains the tested tarball and release metadata as a CI artifact and inspects
the npm tarball without uploading it. Tag builds publish both files as GitHub Release
assets.

`contract.json` records the exact `@modelcontextprotocol/server` version, so
updating that dependency also means updating `protocol.sdk` there and the
contract `sha256` in `packages/client/catalog.json`. If the current
`contractVersion` is already released, raise it in both files and in
`tests/obsidian-mcp-client.test.sh`.

Before enabling npm publication:

1. Configure a ruleset that restricts creation of `mcp-v*` tags to release
   maintainers and prohibits updating or deleting existing release tags.
   Create the GitHub `npm-release` environment and restrict deployments to
   those tags.
2. In npm, authorize direct publishing for `nhangen/obsidian-mcp`,
   workflow `mcp-release.yml`, and environment `npm-release`.
3. Set the GitHub repository variable `MCP_NPM_PUBLISH_ENABLED` to `true`.

The job uses OIDC and publishes the tested tarball. Its dry run does not verify
OIDC authorization. If npm fails after the GitHub Release job succeeds, re-run
failed jobs only so the workflow does not attempt to recreate the GitHub Release.

The metadata is generated from the packed tarball. It records the source commit,
package name and version, SHA-256 of the packaged `contract.json`, SHA-256 of the
tarball, and the Node.js and npm versions used to build it. It intentionally has
no timestamp or runner-specific fields.

To reproduce and inspect a bundle locally, check out an exact `mcp-vVERSION` tag
or full commit SHA and run:

```bash
npm run release:bundle -- --revision <full-checked-out-commit-sha>
ls -l release/
```

Use the full checked-out commit SHA instead of the tag when preparing a bundle
before tagging. The command refuses branch names and refuses a revision that does
not resolve to the checked-out commit. It also requires a clean worktree so the
recorded commit identifies every packed file. It runs `npm ci`, a runtime dependency
audit that blocks high/critical advisories, the package tests,
and the same pack and metadata path used by CI.

For an existing versioned tag, use that exact `mcp-vVERSION` instead. Do not
reuse an old version for a different release. No standalone release exists merely
because this source tree was extracted.

An npm tarball contains a `package/` directory, not an immediately runnable
release root. Extract it into a new versioned directory, enter its `package/`
subdirectory, then install the frozen runtime dependencies:

```bash
cp dist/runtime-lock.json package-lock.json
npm ci --omit=dev --ignore-scripts
node dist/http.mjs
```

Set the required server environment before starting. Build dependencies are not
needed for the prebuilt tarball. Point service working directories and the
`current` symlink to that installed `package/` directory. The build copies the
canonical source `package-lock.json` to `dist/runtime-lock.json` because npm
omits root package-lock files from tarballs. Restoring that copy supports both
npm 11 and npm 12 without depending on shrinkwrap support. Source builds and
production installs use the same dependency versions and integrity hashes.
Dependency downloads still require npm registry access. Do not cut over a live service before
verifying the artifact checksum, contract, configuration and handshake.

## Self-Host Deployment and Service Management

Start with the published package and confirm a read before adding a service
manager. The example below uses a [prebuilt tarball installation](#release-and-installation-contract)
and Linux systemd. On macOS, the same HTTP launcher and environment can run in
the foreground without systemd.

### systemd service example (`/etc/systemd/system/obsidian-mcp.service`)

Create or choose an unprivileged service user and group before installing this
unit. Change `User` and `Group` to match. The service account must be able to
traverse the parent directories and read the vault, the installed package and
`obsidian.local.md`. Point `ExecStart` at the actual absolute path to Node.
Set `ReadWritePaths` to the real, already existing vault path if you enable
writes, and grant that account filesystem write permission. For a read-only
deployment, omit `ReadWritePaths` and keep the vault read-only for that user.

```ini
[Unit]
Description=Obsidian MCP Streamable HTTP Service
After=network.target

[Service]
Type=simple
User=obsidian
Group=obsidian
WorkingDirectory=/opt/obsidian-mcp/current
EnvironmentFile=/etc/obsidian-mcp/server.env
ExecStart=/usr/bin/node dist/http.mjs
Restart=always
RestartSec=5
LimitNOFILE=65536

# Security sandbox
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/srv/obsidian-vault
PrivateTmp=true
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

### Environment configuration (`/etc/obsidian-mcp/server.env`)

Generate a cryptographically secure 256-bit secret (64 hex characters / 32 bytes):
```bash
openssl rand -hex 32
```

Configure `/etc/obsidian-mcp/server.env` with your deployment values:

```ini
OBSIDIAN_LOCAL_MD=/etc/obsidian-mcp/obsidian.local.md
MCP_HTTP_BIND=127.0.0.1
MCP_HTTP_PORT=3000
# Generate a real secret with: openssl rand -hex 32
# Placeholder and example values will fail closed on startup.
MCP_HTTP_JWT_SECRET=<generate-secret-using-openssl-rand-hex-32>
MCP_HTTP_JWT_ISSUER=https://issuer.example
MCP_HTTP_JWT_AUDIENCE=claude-obsidian
MCP_HTTP_ALLOWED_HOSTS=127.0.0.1,localhost,mcp.example.com
MCP_HTTP_ALLOWED_ORIGINS=https://mcp.example.com
```

File permissions must protect credentials (`chmod 0600 /etc/obsidian-mcp/server.env`).
After installing the unit and its configuration, run
`sudo systemctl daemon-reload` and `sudo systemctl enable --now obsidian-mcp`.
Use `sudo journalctl -u obsidian-mcp -n 50` to confirm startup or see failures.

### Reverse proxy TLS termination

Expose the HTTP service exclusively through a reverse proxy terminating TLS. For example, using Nginx:

```nginx
location ~ ^/(mcp|register)$ {
    proxy_pass http://127.0.0.1:3000;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto https;
    proxy_read_timeout 300s;
    proxy_buffering off;
}
```

The server has no OAuth sign-in. Forward `/register` anyway: some MCP clients try
it when a token stops working, and the server's reply there tells the user why.

**Host header validation:** `MCP_HTTP_ALLOWED_HOSTS` validates the HTTP `Host` header received by the server. When Nginx forwards the incoming host via `proxy_set_header Host $host;`, ensure your public domain (e.g. `mcp.example.com`) is present in `MCP_HTTP_ALLOWED_HOSTS`. Alternatively, rewrite the upstream Host header to loopback (`proxy_set_header Host 127.0.0.1;`) if public hostname forwarding is not needed.

### Upgrades, Compatibility, and Safe Rollback

1. **Verification before cutover:**
   - Download the target release tarball and `nhangen-obsidian-mcp-<version>.release.json` metadata asset.
   - Verify the tarball checksum against the release metadata `artifact.sha256`.
   - Extract into a versioned release directory: `/opt/obsidian-mcp/releases/<version>`.
   - Verify the extracted `contract.json` matches `contract_sha256`.
   - Verify an authenticated MCP initialize handshake and its reported version with a configured MCP client. For a user systemd unit with journal access, `node monitor.mjs` also checks these and reports journal telemetry.
2. **Atomic switchover:**
   - Update the active symlink: `ln -sfn /opt/obsidian-mcp/releases/<version>/package /opt/obsidian-mcp/current`.
   - Restart the service: `systemctl restart obsidian-mcp`.
   - Repeat the authenticated initialize handshake and version check. Use `node monitor.mjs` only for a user systemd unit with accessible journal telemetry.
3. **Operational rollback:**
   - Retain the prior versioned release directory (e.g. `/opt/obsidian-mcp/releases/<prior-version>`).
   - If regressions or health check failures occur, point the `current` symlink back to the prior directory and restart:
     ```bash
     ln -sfn /opt/obsidian-mcp/releases/<prior-version>/package /opt/obsidian-mcp/current
     systemctl restart obsidian-mcp
     ```
   - Rollback is atomic and does not modify vault data, commit capture contracts, or existing historical notes.
