# Shared inventory and push contract

## Availability and one refresh

Entities require a successful account poll, a present/current device record and a
known online status (vendor code 1). Missing/unknown status, code 2, a failed poll,
or a failed individual device render makes the entity unavailable. A partial
push event does not clear an account-poll failure.

The optional [Connectivity diagnostic](capability-coverage.md) is the exception:
it remains available to report a fresh, explicit offline observation.

With the new SDK inventory API, one coordinator poll serves every family. Existing
camera platforms keep their camera-only dictionary projection and unchanged
serial-based unique IDs. Non-camera adapters use the same inventory and health.
Temporarily missing devices retain registry identity and stale values, marked
unavailable; newly observed devices/properties are discovered without a restart.
The coordinator owns a timed-out executor worker until it finishes, and does not
start overlapping replacements. The SDK's total request budget bounds its HTTP
work; arbitrary custom blocking hooks still cannot be interrupted by Python.

## Device families

| Family | New HA view | Limits |
| --- | --- | --- |
| Camera | Existing platforms and IDs | No new stream route or optimistic capability inference |
| Detector | Battery percentage and raw contact/water/siren/radio/power diagnostics | Raw enum/radio diagnostics are disabled by default; no assumed radio units |
| Contact / water | Disabled-by-default binary views | Unknown until a model-specific semantic policy is qualified; raw 0/1 is not booleanized |
| Light bulb | On/off light with observed command metadata | No inferred brightness/color temperature scale |
| Smart plug | On/off outlet switch and opt-in power-loss recovery | Recovery requires explicit ownership and channel-1 readback; no inferred power/energy measurements |

The contact/water binary views intentionally remain `unknown` with current SDK
polling. This is not a claim of hardware-qualified detector alarm semantics.
Detector siren control is not exposed. On/off commands use existing public SDK
operations and cached metadata, then request a shared refresh; no optimistic state
is reported as confirmed. No production device actions were used for qualification.

## Channel-99 and credentials

Fresh credential/MFA login uses the required `enable_channel99()` API.
Legacy web-profile tokens cannot be migrated by a header change; push asks for
reauthentication while polling continues. Full SDK token snapshots are retained,
including push state; the password and one-time MFA code are not persisted.

The token callback runs on a worker, waits for a private atomic HA Store write,
and only acknowledges after its file/directory fsync completes. HA's ordinary
Store save can swallow disk errors or defer during shutdown: `AcknowledgedStore`
uses the narrowly scoped `_async_write_data` hook to propagate errors and detect
a return without a completed write. This hook is qualified against HA 2026.10.4;
the dedicated real-HA CI must be updated when moving that baseline. A queued
config-entry update is never treated as durable acknowledgement.

Version-5 config-entry data contains only cloud `type` and the chosen API `url`.
The login name already lives in HA's unique ID; only legacy entries without one
retain a separate `username` for reauthentication. Camera settings stay in options.
Session IDs, internal SDK user IDs, push state and discovery payloads are not copied
into the config entry. The complete opaque SDK snapshot lives exactly once in the
private, atomic `ezviz_cloud.token.<entry_id>` Store, including SDK-required host
binding, replay state and future fields. Private storage is not encryption at rest.

Migration imports the latest matching old private snapshot before the embedded or
flattened legacy snapshot, then strips the public credentials only after fsync.
V4 entries get this auth-only migration; earlier entries retain their camera and
registry migration. Entry/device/entity IDs and existing options remain unchanged.
New login temporarily uses a private staged Store because HA allocates the entry ID
after the flow returns. Setup (or the flow's post-create hook when setup is skipped)
promotes it before deleting staging and its public reference. Failed writes retain
the legacy data/reference for retry; cancelled abandoned staging is cleaned up.

All token owners share one per-entry Store and lock. A fresh login writes a new
private revision; old clients cannot overwrite it or load it as their own session.
Account binding uses HA's unique ID, or the immutable entry ID when absent, not
rotating tokens or a newly entered legacy login name. Reauth explicitly reloads HA
even when the public metadata did not change. A missing private snapshot requests
reauthentication; there is no duplicate config-entry fallback. Token Store removal
waits for late token-producing workers and also deletes unpromoted staging.
The push monitor checks fatal background worker failures, stops the old worker
before recovery, and preserves polling during outages. Runtime cleanup retains
ownership after the five-second foreground unload wait; HTTP closes only after
owned login/action, push and polling workers finish. Reload cannot start a new
client while a previous runtime is still stopping. Failed platform unload keeps
the existing runtime intact. All shared-client actions participate in coordinator ownership: camera motion
and wake, buttons/PTZ, switches/lights/sirens, account alarm actions/status,
numbers/selections/text, media alarm metadata and Options Flow SDK calls.
Services use HA's async methods; cancelled callers cannot cancel their executor
workers. HTTP closure drains both polling and action futures. Fresh credential
clients and push startup/cleanup keep their separate explicit lifecycle owners.
Entity and service IDs remain unchanged except the explicitly
[retired legacy image-URL sensor](upgrading.md#breaking-change-legacy-alarm-image-url-sensor-removed).

Diagnostics use only cached allowlisted scalar/health fields and credential-free
push health; they do not fetch the account again or include full token/session,
image URL, raw vendor payload, serial-keyed dictionaries or local credentials.

## Published SDK requirement and release history

The [manifest](../custom_components/ezviz_cloud/manifest.json) declares the
minimum supported SDK (`pyezvizapi>=3.0.0`); CI and local check profiles install
the exact published version in [`requirements/sdk.txt`](../requirements/sdk.txt)
(`pyezvizapi==3.0.0`). See [Development and checks](development.md) for the current
environment setup. No editable SDK checkout, direct-Git manifest requirement or
unpublished dependency is required.

### Historical SDK milestones

The [published 2.1.0 release](https://pypi.org/project/pyezvizapi/2.1.0/) contains
[pyEzvizApi PR #427](https://github.com/RenierM26/pyEzvizApi/pull/427), LAN RTSP
controls and the alarm epoch correction. This integration directly uses
`poll_devices()`, typed snapshots, `enable_channel99()`, durable callbacks and
push health diagnostics. There is no obsolete-SDK loader, credential-login or
constructor fallback. SDK 2.1.0 adds the explicit `feature_code` identity API
([#433](https://github.com/RenierM26/pyEzvizApi/pull/433)) and intercom `Video`
resource selection ([#434](https://github.com/RenierM26/pyEzvizApi/pull/434));
that qualification did not include physical HPD7 confirmation for SDK issue #432.
Existing config-entry/registry migration and web-profile
reauthentication remain: those migrate user data, not SDK versions.

The [published 2.2.0 release](https://pypi.org/project/pyezvizapi/2.2.0/) retained
the primary HTTP cause when modern and legacy switch endpoints both failed
([#436](https://github.com/RenierM26/pyEzvizApi/pull/436)), including mixed HTTP
statuses. [Published 2.4.0](https://pypi.org/project/pyezvizapi/2.4.0/) became
the minimum at the [SDK feature boundary migration](sdk-feature-boundary.md);
it supplied the audio, port, capability, tracking and multi-lens image helpers.
CI runtime jobs for that baseline installed 2.4.0 from PyPI.

The shared inventory and push work superseded the older channel-99 proposal #234
without adopting its obsolete SDK pin or alternate runtime implementation.

## Image CPU and shutdown ownership

Last motion and Snapshot images retain separate, stable entity IDs. Both reject
older downloads after a URL, encryption-key or capture generation update.
Decryption, JPEG scanning, PIL decode/cropping and proxy decryption execute on
owned worker tasks with immutable byte/key/lens inputs, not on HA's event loop.
The image proxy releases its downloaded response and never forwards incoming HA
authentication headers; it refuses requests once the integration is stopping.

An executor call alone is not shutdown ownership. HA can cancel background
futures before its stop event while the underlying threads continue. Critical
worker tasks are tracked before dispatch (non-eager start), shielded from caller
cancellation, retained by their integration owner, and joined through temporary
stop listeners. Completion removes those listeners. Polls, actions, push
connect/health/stop, credential login, token saves and cleanup use this boundary.
Cancelled background push monitors are distinct from their still-owned workers.
The stop callback is registered before login/first refresh so initial setup cannot
start platforms or push after shutdown begins. It awaits completed cleanup rather than
returning at the five-second foreground-unload deadline. The framework's forced
shutdown deadline remains a limit; arbitrary OS threads are not cancellable.

Coordinators receive their config entry explicitly rather than relying on the
ContextVar fallback. HACS declares HA 2026.12.3 as the supported minimum on this branch.

## Historical runtime qualification

The [original shared-inventory qualification](https://github.com/RenierM26/ha-ezviz/pull/236)
used SDK 2.1.0 and included
52 acceptance controls on the matching HA 2026.10.4 test plugin and 305 native
tests on actual HA 2026.10.4 and 2026.11.0, with neither the HA test plugin nor
inconsistent dependency overrides in the native suite. They covered real
atomic/fsynced storage, failures/deferred writes, cancelled token producers,
actual Core shutdown, cancelled push/credential workers, late capture suppression,
off-loop image/proxy processing and bounded listener lifetime.

These were isolated API/lifecycle controls, not a production-instance upgrade or
live media/broker/hardware qualification. The unmodified Core HTTP module emitted
an aiohttp inheritance deprecation warning in those environments; no integration
warning or validator was suppressed. For today's profiles and commands, see
[Development and checks](development.md).

## Narrow hassfest exception

Current hassfest compares custom dependencies against every optional core
integration's requirement, even when unused. Built-in EZVIZ pins
`pyezvizapi==2.6.0` in HA 2026.12.3 (`==1.0.5.0` in older validators).
Neither satisfies this custom integration's minimum.
Custom-only real-HA acceptance is qualified separately. **Do not enable built-in
EZVIZ alongside this integration**: their shared package requirements conflict
and simultaneous operation is not qualified.

The hassfest workflow runs the current stock container and all its validators
through `tools/check_hassfest.py`. It converts only this exact requirements error
for custom `ezviz_cloud`, with the sole requirement `pyezvizapi>=3.0.0`, into a
visible GitHub warning. All other errors remain fatal, including malformed
manifests/requirements, other packages and changed core/SDK version conflicts.
There is no blanket `continue-on-error`, skipped requirements plugin, altered
runtime dependency or replacement core requirement file.

When Core's requirement is compatible with the manifest requirement, stock
validation produces no matching error and the exception is unused. Remove the
wrapper after upstream alignment; review any changed mismatch rather than widening
it automatically.

## Firmware status and plug channels

The plug relay uses device channel 0 rather than a later unrelated outlet.
If `channelNo` is missing, the relay uses the SDK's unscoped fallback.
[Power-loss recovery](capability-coverage.md) requires explicit channel 1
for both readback and writes and never uses that fallback.

Firmware availability accepts positive codes; progress remains active through upgrading,
rebooting, waiting and downloading. Existing camera update IDs stay unchanged;
update entities expose `upgrade_status` and `upgrade_phase` as state attributes.
No firmware upgrades are performed by the acceptance tests.

## Reproduce offline acceptance

Use the separate acceptance environment described in
[Development and checks](development.md), with both
`requirements/dev.txt` installed, then
run `python tools/check.py acceptance` in that environment.

Tests use actual HA classes and disk storage in temporary config directories,
synthetic account/device data, and mocked outbound account/command boundaries.

### Host-bound token rejection during startup

The published SDK derives a feature code from its host MAC identity. A channel-99
snapshot with a missing or different feature code is rejected by `EzvizClient`
**during construction**, before `login()` and before its HTTP session is allocated.
Setup classifies this as `ConfigEntryAuthFailed`, so HA opens the normal reauth flow
instead of reporting an unexpected setup exception. Constructor connectivity errors
remain retryable. Neither path rewrites the stored feature code, drops push state,
or silently rolls back to an embedded legacy token when a newer private snapshot fails.

Tests reproduce the original traceback using the real SDK constructor and HA's real
entry setup handler. They cover config-entry/private snapshots, fresh reauthentication,
real Store stop/restart, and independent Python processes with synthetic host MACs.
A stable host resumes the unchanged snapshot; changing the simulated host rejects it
until a fresh login is created. These tests do not establish why a particular dev
container's identity changed, and no production identity override is introduced.


## Persisted installation identity

The integration owns a private, atomic HA Store record keyed by a hash of the
account's existing unique ID (or immutable entry ID for legacy entries). It saves
a 32-character installation identity **before** constructing the first credential
client. All setup, initial login, MFA and reauthentication clients receive it as
`feature_code=`. Account flows share a lock; cancellation does not cancel a pending
owned save. Disk/acknowledgement failure stops authentication and shows the existing
credential-storage error instead of proceeding with an unpersisted identity.

On first adoption, a valid identity from this account's trusted existing private
or legacy token is saved unchanged, even if the current container MAC differs.
The complete token, future SDK fields and push counters are not relabeled or reset.
New accounts without such a token get a random UUID identity. An existing saved
identity wins over a conflicting token; normal SDK validation requests reauth for
invalid/missing/mismatched channel-99 credentials. Genuine reauth may establish new
credentials and replay state under the same persisted identity.

Identity is not stored in public config-entry data, entity state or diagnostics.
Removing the account cleans up its identity via HA's Store API after retained
workers finish. A damaged existing identity record is a retryable storage failure,
not permission to silently generate another identity; restore the persistent HA
configuration from a known-good backup, or deliberately remove/re-add the account
through the UI if restoring is inappropriate. Do not hand-edit `.storage` records.
A cancelled initial flow can retain its non-credential identity anchor for retries;
no password, token or account name is stored in that anchor.

Keep the HA configuration directory persistent across container recreation. A
stable identity does not bypass token expiry, revocation or MFA. Do not run two
clones with the same credentials/push replay state concurrently. Offline tests
verify acknowledged saves, actual HA Store restart with changed synthetic MACs,
SDK constructor validation, all four login paths, corruption, cancellation,
concurrent selection, account removal and established-identity reauthentication.
This is software regression evidence, not a live cloud/device soak guarantee.


## Independent camera credential queries

Fetching the encryption key and fetching the verification/sticker code are
separate EZVIZ cloud requests. One can succeed while the other is rejected, even
when the camera is online and its existing RTSP credential works. The options
flow identifies which credential query failed; it does not infer an account
permission problem from a generic vendor error such as 2009.

A failed request never commits partial settings. Any encryption key already
retrieved remains in the form, together with the existing saved verification
credential when available. Review and submit to save the successful key without
retrying the failed sticker-code query. To fetch only an encryption key, leave
the existing verification credential unchanged and enter `fetch_my_key` only in
the encryption-key field. This also applies to the one-time-code flow. No working
verification credential or RTSP-authentication mode is silently overwritten, and
vendor response bodies/keys are not included in the failure message.

This improves query reporting and recovery; it does not fix or bypass EZVIZ's
cloud rejection. Online status, permissions and RTSP success do not establish
that its sticker-code retrieval endpoint will succeed.
