# Device service integration interface

Version 0.4.0 adds independently authorized network byte streams over the authenticated device WSS connection. `networkEnabled` defaults false and does not depend on desktop control `enabled`. `supportsNetwork` identifies compatible clients. The server resolves only public HTTP/HTTPS destinations on ports 80/443; the client independently validates DNS and pins the selected IP before connecting. Framed data uses bounded windows/acknowledgements, EOF half-close, per-owner limits and explicit close on authorization loss. The server never resends an unknown request. Implementation: `backend/device_network.py`, `clients/windows/internal/client/network.go`; product and production evidence: [extensions and network](extensions-and-network.md).

The shared wire protocol and product boundaries are in `device-client-development-plan.md`.

`backend.devices.authenticate_device(db, authorization)` is asynchronous. `authorization` accepts a Request-like object with `.headers`, or the complete `Bearer <token>` header value. `db` can also be an existing transactional connection exposing `one()`. It returns the current joined row with `id` (device UUID), `owner_id`, `display_name` (account name), `permissions`, `authorization_version`, `group_policy_version`, `revoked_at`, `enabled`, `platform`, `name`, and `client_version`. It checks the token digest, active account, `startProfile` and revocation on every call. It never returns the token itself. Device table name is `devices`.

`backend.devices.current_owner(connection, actor)` checks the current active account and effective group `startProfile`, and checks authorization/policy versions when supplied in actor. A web/Agent actor must have its actual authenticated `id`; never construct this from request parameters.

`app.state.devices` is a `DeviceService(db)` with asynchronous methods:

- `list_devices(actor) -> {devices:[...]}`
- `create_pairing(actor) -> {code,expiresAt,endpoint}` (uppercase 16 hexadecimal characters, 10 minutes, one use)
- `pair(body, source_ip) -> {deviceId,token,owner:{displayName},endpoint}`
- `revoke(actor, device_id) -> {device:...}`
- `create_task(actor, device_id, {requestId,action,params}) -> {task:...,replayed:bool}`
- `list_tasks(actor, device_id) -> {tasks:[...]}`
- `get_task(actor, device_id, task_id) -> {task:...}`
- `cancel_task(actor, device_id, task_id) -> {task:...}`
- `handle(actor, method, path, body)` for `/api/devices` operations.

All actor-facing operations recheck current principal and strict device ownership. Admin is not an ownership bypass. Device credentials are revoked by `revoke`; file service must revalidate device credentials for each operation and before publishing completed data.

Native client unbind uses `DELETE /device/self` with the device Bearer token and no browser Origin. It revokes the device server-side, closes its live WebSocket, and returns `{ok:true}`. The original token subsequently returns 401. Offline local removal cannot claim that server-side revocation completed; the client must explain that the user should revoke the device on Web.

Pairing requests are persistently limited to 60 attempts per source in ten minutes, including malformed codes. Only requests accepted on the fixed device ingress UDS `(ROOT/.device-ingress/device.sock, None)` may use Nginx's overwritten `X-HNM-Device-Client-IP` as their source identity. TCP requests and every other Unix listener ignore that header. The direct ingress must set it from `$remote_addr`, never from a client-supplied forwarding header.

WebSocket JSON control messages are bounded to 64 KiB; task parameters to 16 KiB and task result JSON to 48 KiB. The transport uses server `welcome`/`heartbeat_ack`, device `hello`/`heartbeat`/`task`, and server `command`/`cancel`. Task result JSON is not a channel for screenshot Base64 or files. `unknown` is a non-terminal blocker; a reconnecting client's persistent terminal result can reconcile it, but no pending task is automatically resent.

`welcome` also contains `unknownTaskIds:[...]` for the current device only. A reconnecting client reports the journal's true state for those IDs. If an ID was never received, the client must durably record an execution-blocking tombstone before replying `{type:"task",taskId,state:"interrupted",unseen:true,error:"..."}`. The server only accepts a new unseen report while the stored state is `unknown`; exact repeats of its already stored `interrupted` terminal result are idempotent. The client never executes an unseen task while reconciling it. Every successfully persisted task update receives `{type:"task_ack",taskId,state}`. Keep unacknowledged results across reconnects; only acknowledged terminal results may be compacted, preserving task IDs and hashes against replay. A new device binding uses a fresh journal.

Signed Agent route integration: `device_agent.MAX_BODY`, `device_agent.Bridge().verify(owner,stamp,signature,raw)` and `await device_agent.handle(db,runtime,devices,owner,raw,disconnected)` are invoked lazily by `/internal/device-agent/{owner}`. This route has no browser-cookie authorization and must authenticate its independent signed envelope in the device Agent module.

The signed Agent `tasks` action returns up to 50 task summaries: `summary:true`, `params:null`, `result:null` and an error excerpt of at most 256 characters. Use `status` for a single task's complete parameters and result. This keeps task history within the host broker's 192 KiB response limit even when previous operations have large outputs. The Web task-list protocol is unchanged. Device lists are limited to 64 recent records, with at most 16 active bindings per owner.

Task `expiresAt` is created 24 hours ahead for `files.upload` and `files.download`, allowing large transfers and offset-based recovery. All other tasks expire after ten minutes. The client's sensitive-operation approval wait remains independently limited to ten minutes; a long file-transfer lifetime does not extend the local approval window. Pairing codes retain their separate ten-minute expiry.

## Optional updater protocol 1 (Windows 0.2.x+, macOS 0.7.0+)

Device aliases are owner-managed: `PATCH /api/devices/{id}` with `{name}` validates 1–80 characters, CSRF/ownership and audits. `hello.name` is validated but never overwrites the stored alias after pairing.

New clients add `updater:{protocol:1,autoUpdate:bool,arch:"amd64"|"arm64",state,message}` to hello and periodic heartbeat. This is optional for legacy clients; the server sends no new message type without capability negotiation. State is one of idle/checking/available/downloading/restarting/failed/denied/busy/up_to_date. Lists expose supportsUpdate/autoUpdate/updateState/updateMessage only as current online observations and `latestClientVersion` as the published release version.

An authenticated owner may `POST /api/devices/{id}/update` with `{}`. Require live connection, explicit local auto-update observation, a newer signed release and no active/unknown device tasks; ordinary operation enabled is independent. Server rechecks the credential and sends `{type:"client_update",requestId,version,expiresAt}`. The client rechecks its local setting, expiry, idle state and current signed target; no URL or executable command is provided. It retains the last remote request ID to reject duplicates. No offline queue or automatic replay; HTTP `sent:true` means dispatched, not installed. Live progress is transient; reconnect version is the completion evidence and the request is audited.

Native Bearer-authenticated `GET /device/update/{arch}` returns `{payload,signature}` (base64). Verify Ed25519 using the compiled public key before parsing payload fields; format `HNM-CLIENT-UPDATE-1`, version/platform/arch/size/sha256/path are signed. `GET /device/releases/<sha256>.exe` (Windows) or `.zip` (macOS arm64) returns an immutable artifact with fresh credential checks. The authenticated binding platform selects the release directory and metadata; Mac credentials cannot fetch Windows EXEs and Windows credentials cannot fetch Mac ZIPs. macOS 0.6.0 and older need one manual bootstrap install. Both native routes reject browser Origin/fetch metadata and query parameters. Exact ingress paths only, same fixed TLS host and port; no redirect or downgrade. Authenticode is a separate, currently unavailable publisher signature. See [operations and actual Windows evidence](device-updates.md).

Clients 0.7.0+ advertise `network:{protocol:1,enabled:true}` by default after binding/restoring credentials, independent of desktop control. No local network checkbox is exposed. Unbind, shutdown, expired authorization and disconnect close streams. Old clients retain their existing opt-in protocol. Public-destination/DNS validation, ownership, account permissions and request non-replay remain enforced.

## Local full control and approval window (2026-11-07)

The optional `control` object in hello/heartbeat is `{protocol:1,fullControl:boolean,approvalSeconds:60,unattended?:boolean}`. Old clients may omit it. It is observational: the server cannot enable local full control. Only live connections with their main operation switch enabled can report effective full control.

`command.approvalExpiresAt` is task creation plus 60 seconds. New clients enforce the earlier of this absolute time and their own receive time plus 60 seconds; synchronize Windows system time. The server checks queued/received/awaiting_approval approximately every 3 seconds and requests cancellation after the cutoff; it never invents a terminal result. Running tasks retain their execution limit. Old clients require this compensating cancel and should update.

Authenticated owner-only `GET /api/devices/authorization-waits` returns `{waits:[{taskId,deviceId,deviceName,createdAt,deadline,cancelRequested}],serverTime}`. The chat UI observes these owner-wide waits only while its current session has an active run; it cannot authorize them. CLI task/wait use a shared 60-second budget including task-creation latency and preserve task identity/state after an unconfirmed status read. See [rules, limits and evidence](device-control.md).
