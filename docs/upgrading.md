# Upgrading, credential storage and rollback

This guide covers upgrading from **0.4.2** to **0.5.0** and older migrations
from `0.2.0.25`. Read the [0.5.0 release notes](../CHANGELOG.md#050)
and [release status](../README.md#release-status) before installing.

## Before upgrading

1. Record your installed tag/commit, HA version, enabled custom/built-in EZVIZ
   entries, important entity IDs and automations that use encryption-key text state.
2. Keep a restorable HA/configuration backup from **before** the upgrade, including
   hidden private storage, integration files and config-entry options. Treat it
   as private; a component source ZIP alone does not contain credentials/state.
3. For **0.5.0**, upgrade to **HA 2026.12.3** or later first. This release
   requires **pyEzvizApi 3.1.0+**; let Home Assistant manage the dependency.
   If you cannot upgrade HA, stay on 0.4.2. Do not enable built-in EZVIZ alongside
   this integration. Check [stacked JPEG requirements](setup.md#before-installation).
4. Upgrade through your chosen installation method and follow its restart prompt.
   Keep the same HA config volume. Confirm polling, push, entity identities and
   representative functions separately; do not assume cloud or physical success
   from code installation alone.

## Moving from 0.4.2 to 0.5.0

- Review [notification switches](capability-coverage.md#push-notification-switches)
  in automations, scripts and dashboards. Cameras reported as shared no longer
  expose alarm, call or offline notification switches. Even on an owned camera,
  each switch needs its own observed setting. After reload a saved switch can
  show **Not provided**. Leave its ID in place if support might return. Guard
  actions against `unavailable` and target the switch by entity ID.
- Check [Wi-Fi automations](capability-coverage.md#automation-compatibility).
  On Ethernet, camera SSID and signal sensors now report `unavailable`.
  Missing telemetry on an otherwise current online camera is `unknown`.
- If you use `ezviz_push_event`, do not count camera setting reports as alarms.
  Use the observed switch state instead. The optional [push diagnostics](troubleshooting.md#push-delivery)
  can help distinguish a quiet camera from a disconnected listener.
- Before upgrading, make sure you can [restore the pre-upgrade backup](#recovery-and-rollback).
  Replacing the component files alone does not undo changes to stored state.

## Breaking change: camera light switch availability

Camera light switches now require matching device capabilities and device-wide
state. **Flicker light on movement** is no longer exposed for cameras shared
with the configured EZVIZ account. Check automations and dashboards that target
removed switches. Use the camera owner's account where appropriate.

## Existing entry migration

Historical per-camera entries/settings are consolidated into cloud-entry options.
Current account metadata is version 5; old token layouts are imported into a
single private SDK snapshot before public credential copies are removed. Stable
entry/device/entity identities and existing options are preserved by the qualified
migration paths, except for the explicitly retired URL sensor described below. Failed writes keep the prior data/reference for retry rather
than acknowledging an uncommitted migration.

Existing private snapshots preserve opaque SDK fields, host identity and push
replay state. A missing snapshot asks for reauthentication; it does not silently
fall back to duplicate stale config-entry tokens. A fresh login uses the same
persisted account identity. Expired/revoked credentials can still require reauth.
Do not hand-edit/delete `.storage`, copy tokens from another active deployment or
change a container MAC to try to repair account auth.

## Breaking change: legacy alarm-image URL sensor removed

The diagnostic sensor with unique-ID suffix `_last_alarm_pic` is retired. It put
signed/private media URLs into HA state and could exceed HA's 255-character state
limit ([#222](https://github.com/RenierM26/ha-ezviz/issues/222)). It is **removed**,
not truncated, replaced with another URL attribute, or renamed into an image.

Before upgrading, find references to your actual sensor entity ID (including any
custom name) in automations, scripts, templates, dashboards, helpers/groups and
external consumers such as Node-RED. Replace image-display/download consumers
with the existing **Last motion image** entity from that device's page. Its
unique-ID suffix is `_last_motion_image`; lens-specific images, the separate
**Snapshot** image and media-browser images remain available. Their entity IDs
are unchanged. They expose images through HA, not the old raw URL sensor value.
Do not assume the old URL-valued template can be replaced with an image's state;
choose the appropriate image entity/action for that consumer instead.

On successful sensor-platform setup, the integration uses HA's registry API to
remove only this account's `ezviz_cloud` **sensor** rows for the retired key,
including historical `<serial>_<name>.last_alarm_pic` / uppercase-key forms,
renamed entity IDs, disabled entries and absent cameras. This runs before normal
unique-ID migration, so retired rows do not generate an unmapped-ID repair.
Other accounts/platforms, image entities and sibling sensor IDs are untouched.
The internal SDK image URL remains in memory for image retrieval/media browsing.

This automatic retirement does **not** rewrite users' dashboards/automations or
purge old signed URLs from recorder/history/logs/backups. Review those consumers
before installing; keep the pre-upgrade backup described above. No household HA
configuration is changed merely by merging this code PR.

## Breaking change: encryption-key text state is write-only

Text entities with the stable unique-ID suffix `_camera_enc_key` retain their
entity IDs and `text.set_value` action, but always report an empty state and do
not restore the previous secret. Read-only clients must obtain configuration
through appropriate internal credential ownership, not a text entity's state.

Update automations/templates/scripts that read that old state. Configure camera
credentials through **Options → Camera Settings**. An empty text state is expected
and does not mean the saved key was lost. Writing a new key is a device operation,
not a harmless way to query it. This change does **not** purge existing recorder,
history, logs or backups containing earlier values.

## Recovery and rollback

To go back from 0.5.0 to [0.4.2](https://github.com/RenierM26/ha-ezviz/releases/tag/0.4.2),
select 0.4.2 in the store if available, or follow the [manual installation
steps](setup.md#manual-installation) with the 0.4.2 archive. Replace the
component directory rather than mixing files from both versions. Restart HA
and verify your entities and automations. Both versions use config-entry
format 5.2, but reinstalling code does not undo settings or credential changes.
If the older version cannot load your entry, use the matching pre-upgrade backup.

- For a recovered vendor timeout, leave the working installation alone; use
  [health/permission troubleshooting](troubleshooting.md) first.
- For actual missing/expired credentials, use HA's same-account reauth prompt.
  After fixing storage permissions/free space, reload as appropriate; do not
  delete the private snapshot as a routine reset.
- Reinstalling an old component version does **not** reverse config-entry/token
  migrations. Older code may reject version-5 entries or misunderstand storage.
  There is no promise of source-only downgrade compatibility.
- If the older integration loads after a downgrade from the multi-lens version,
  restore any custom RTSP path in **Configure → Camera Settings → select the
  camera → RTSP path**. The older version does not read the migrated
  `rtsp_stream_path` option and otherwise uses `/Streaming/Channels/102`.
  Note custom paths before downgrading. If the old entry does not load, use a
  matching pre-upgrade backup instead.
- A coherent rollback may require the **matching pre-upgrade backup**, including
  integration code and relevant configuration/private state. A full HA restore
  also rolls back unrelated changes and restarts HA; choose that scope deliberately.
  Do not combine arbitrary old token files with newer replay/account state.
- Do not run the live instance and a restored clone simultaneously with the same
  token/replay state. Do not delete/re-add the integration casually: that can
  change identities and require credentials/permission work again.

See [the detailed storage/migration contract](shared-inventory.md#channel-99-and-credentials)
and [lifecycle limits](lifecycle-audit.md) for technical boundaries.
