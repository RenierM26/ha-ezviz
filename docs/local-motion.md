# LAN local motion (unreleased)

**Local motion** is an opt-in Home Assistant event entity for compatible
mains-powered Hikvision/EZVIZ cameras. It leaves cloud motion unchanged.
The camera needs to support alarm-destination configuration via TCP **8000**
and send a channel-1 motion upload recognizable by the current SDK. The
**Air Husky (CS-CV310-A0-1B2WFR)** is the only model tested so far. Battery
cameras and doorbells are not offered.

1. If you haven't already, configure and validate the camera's **Local LAN
   control** credential in **Camera Settings**. Local motion reuses that
   credential; it never guesses or tries a different one.
2. Open **Configure → Local motion** and select a camera, then turn on **Enable Local motion**. Home Assistant
   gets the camera's IPv4 address from inventory and uses its network route
   to pick the listening address. There are no manual IP or port fields.
3. If the camera already has a different alarm destination, confirm before
   replacing it. The integration reserves TCP **7200** on Home Assistant
   before writing and verifying the camera setting. Cameras on the same route
   share that receiver; enable each camera separately. An already matching
   destination is reused without a write. Changing a destination requires an
   SDK with guarded writes; the published SDK 2.9.0 can only reuse a match.
4. Trigger motion and check the event entity. Its `delivery` attribute changes
   from `waiting` to `verified` on the first accepted upload. Each accepted
   upload emits a `motion` event. Camera retries may emit repeats because
   there is no unique incident ID. No motion-clear or hold timer is synthesized.

Use the receiver only on a trusted LAN. Matching the expected IP and serial
is not authentication. Never expose TCP 7200 to the internet or depend on
this entity alone for safety or security. Cloud login and initial inventory
remain required. A container must expose its selected LAN address to the camera;
a stable HA LAN address is recommended.

Select the camera and turn off **Enable Local motion** to stop its events and
restore its prior destination if the integration may have written it. A
selection that never attempted a write can be cleared even while offline.
Other enabled cameras keep their own settings. Disable Local motion on the
camera before disabling its LAN control credential.
If the camera is unreachable or someone changed its destination elsewhere,
the integration will not overwrite it or discard the saved rollback record.
Correct the camera state first, then retry. Disable local motion before
deleting the account entry or changing the HA receiver's address. When inventory
first learns a usable address or reports a changed valid camera address, the entry reloads to use it without changing
the event entity ID.

The automatic setup and rollback flow still needs a physical-camera test.
The earlier Air Husky test verified uploads, not the new automation.
