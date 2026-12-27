# Installation and setup

These instructions cover stable **0.4.2** and release candidate **0.5.0rc1**.
Check the [release status](../README.md#release-status) first.
UI names below match the integration's English strings; HA/app translations can
vary. No account login or physical-device setup was performed to validate this
rewrite; flow behavior is covered by the native HA tests.

## Before installation

- Use an EZVIZ account that can already see the devices in the current EZVIZ app.
  Register/add/manage devices through that app and current vendor guidance. The
  old account-registration/web-login links are not prerequisites.
- Check your selected release's HA/Python requirements. Published 0.4.2 requires HA
  2026.10.4+. The 0.5.0rc1 candidate requires HA 2026.12.3+. Both require Python
  3.14.2+. If you cannot upgrade HA to 2026.12.3, stay on EZVIZ 0.4.2. Do not
  replace HA OS/Container's managed Python.
- Let HA install the SDK. Version 0.5.0rc1 requires `pyezvizapi>=3.1.0`.
  HA's camera component supplies PyTurboJPEG. For legacy stacked JPEGs, the native
  `libturbojpeg` library must also be available in the HA runtime. Separate
  channel-tagged pictures do not need cropping. See [multi-lens cameras](multi-lens.md).
- Do not run alongside built-in EZVIZ: HA 2026.12.3 pins `pyezvizapi==2.6.0`
  there. The narrowly documented CI exception is
  not proof that both can load together. Do not force-install SDK packages into
  HA to hide a dependency conflict.
- For an existing installation, first read [upgrading and rollback](upgrading.md).

## Install a selected release

### Store installation

- On HA **2026.11 or later**, use **Marketplace → Custom repositories**. Add
  `https://github.com/RenierM26/ha-ezviz` as a custom repository, find EZVIZ
  under **Cameras**, and install the published release you want. See the
  [Marketplace instructions](https://www.home-assistant.io/integrations/marketplace/#custom-repositories).
- On HA **2026.10.4 through 2026.10.x**, use standalone **HACS → Custom repositories**,
  add the same URL with type **Integration**, and select **0.4.2**. See the
  [HACS instructions](https://www.hacs.xyz/docs/faq/custom_repositories/).

Choose **0.4.2** for stable installations. For testing, select **0.5.0rc1**
only if it is published and offered as a prerelease. Follow the store's restart
prompt. Installing from the store does not install unpublished changes on `main`.

### Manual installation

Download the selected tag/commit from this repository. Copy only
`custom_components/ezviz_cloud` into HA's configuration directory at
`custom_components/ezviz_cloud`, preserving that layout. Do not copy the whole
repository as a component or nest another `custom_components` folder inside it.
Restart HA once after installing/replacing integration code. There is no
`configuration.yaml` account block to add.

Testing a development commit manually requires recording its exact SHA; a
manifest version alone does not identify untagged development changes. Installing
files, a store download, and restarting HA are distinct from configuring an account.

## Add the cloud account

1. Open **Settings → Devices & services → Add integration → Ezviz(Beta)**.
2. Enter your EZVIZ account login and password. Select the correct account region.
   Presets are **EU** and **Russia**; use **Custom** only with a known account API
   hostname from appropriate vendor/account guidance. The SDK uses HTTPS; custom
   input must not contain a path, port, user information, query or fragment.
3. Timeout defaults to **25 seconds**, accepts integers **1–300**, and bounds
   requests. It does not change the shared **30-second polling interval**.
4. If verification is required, choose a delivery method and submit to request
   the first code, then enter it. You can also switch methods or request another
   code. For a bound phone,
   you can look up additional methods using your telephone country code. Lookup
   alone does not send a code.
   If EZVIZ requires image or account security verification, use the EZVIZ app and
   restart the Home Assistant flow; Home Assistant does not display or solve that
   challenge. The same flow applies to reauthentication. An incomplete challenge
   does not replace saved credentials. The integration does not persist the
   account password or one-time code.
5. Once the initial account poll succeeds, HA loads the entities; push starts in
   the background. Optional push startup is not a reason to withhold all entities.

A shared account can expose a device without granting every command or key-fetch
permission. Availability/capability observations are not permission grants.

## Camera settings

Open the integration entry's **Configure/Options → Camera Settings**, choose a
camera, and review **Camera settings**. The entry must be loaded and not stopping.
**Cloud Settings** contains the account timeout, not camera streaming options.

| Field | Meaning |
| --- | --- |
| Username | Local RTSP username, default `admin`; not necessarily the cloud login. |
| Verification code | Device sticker/verification credential, **not** the temporary SMS/MFA code. Enter a known value or `fetch_my_key` to request it from EZVIZ. |
| Encryption key | Device video/image encryption credential. Enter a known value or `fetch_my_key` to request it. It can differ from the sticker code and cloud password. |
| RTSP playback credential | A two-choice dropdown selecting encryption key (default) or verification/sticker code for the RTSP connection. The stored `rtsp_uses_verification_code` boolean is unchanged; this is independent of the LAN-control source. |
| RTSP path | Path only, default `/Streaming/Channels/102` (commonly sub-stream). `/Streaming/Channels/101` is a common main-stream path, not a promise for every model/NVR. Saved as `rtsp_stream_path`. Existing `ffmpeg_arguments` values are migrated automatically. |
| Test RTSP connection | An opt-in existing SDK wake/DESCRIBE credential probe, unchecked by default. Enabled LAN control is always validated first. A known off service leads to an explicit enable offer. Leaving its enable box unchecked still tests the selected playback credential without changing the camera; no write occurs merely by selecting a LAN source. |
| Local LAN control (HCNetSDK) | Disabled, enabled using the existing verification/sticker code, or enabled using the existing encryption key. This shared LAN authentication choice is independent of the playback credential checkbox; see [local RTSP service control](local-rtsp.md). |

The camera IP and playback port come from the device's cached discovery data;
there is no IP/port field in this form. HA builds the RTSP URL from those values,
the selected credential and path. Do not paste a complete credential-bearing URL
into the path field or post one publicly.

**Probe limitation:** the current credential test contacts port 554 with the
SDK's default test URI. It does not use the configured playback path/port and is
not a complete playback/codec/browser test. A successful probe is not proof that
the selected stream will play, and a failed probe need not prove the configured
playback path is invalid. Review model support/network access separately.

Leaving a field as `fetch_my_key` requests that credential; blank is not documented
as an equivalent fetch instruction. Fetches can require separate one-time codes
for verification credential and encryption key. Enter the code for the action
being requested, then review the resulting form and submit it to save. A failed
fetch/validation does not commit partially resolved options; a previous successful
field can be retained as a prefill for review. The test flag and temporary codes
are not persisted. Saving successful options reloads the integration.

Do not disable camera encryption merely to complete setup. There is no guarantee
that every model exposes a fetchable sticker code/key or supports local RTSP.
See [permission and RTSP troubleshooting](troubleshooting.md).

## Where credentials live

- Per-camera credentials/settings are in the cloud entry's options, not ordinary
  readable encryption-key entity state.
- Main keeps one opaque SDK token snapshot in private HA Store and persists a
  stable per-account installation identity before login. Keep the full HA config
  volume persistent across container recreation.
- Private Store is not encryption at rest; treat configuration/backups as private.
  Do not clone token/replay state into concurrently active HA instances.

See [upgrading/storage recovery](upgrading.md) and the
[detailed storage contract](shared-inventory.md#channel-99-and-credentials).

## Optional local RTSP service control

See [local RTSP service control](local-rtsp.md) to add a configuration switch for
supported non-battery cameras whose firmware disables RTSP periodically. This
uses the Local LAN control (HCNetSDK) dropdown on the existing Camera settings form,
reusing its username and explicitly selected credential. It does not change the
separate RTSP playback credential choice.
