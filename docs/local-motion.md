# Air Husky local motion (unreleased)

The optional **Local motion** binary sensor listens for channel 1 motion uploads
from one Air Husky (**CS-CV310-A0-1B2WFR**) per EZVIZ account entry. The existing
cloud motion entity does not change. The integration still needs its normal
cloud login and initial inventory.

1. Use stable, private IPv4 addresses for Home Assistant and the camera (for
   example, DHCP reservations). In the EZVIZ integration's **Configure →
   Local motion**, select the Air Husky, enter both addresses and choose an unused
   TCP port (default **7200**). The bind address must exist on the host/interface
   visible to Home Assistant; container deployments must make the endpoint
   reachable from the camera. Each enabled account needs a distinct endpoint.
2. Check that the **Local motion** sensor is available before redirecting any
   traffic. If it is unavailable, check the address and port and reload the
   integration. If the menu does not appear, check whether the inventory reports
   the exact model above; a generic CV310 identifier does not enable this feature.
3. Separately, record the camera's current alarm destination and explicitly
   configure the camera to upload to the Home Assistant endpoint. The integration
   does **not** set or restore this destination. See the
   [SDK's alarm-destination notes](https://github.com/RenierM26/pyEzvizApi/blob/v2.9.0/docs/lc1c-lan-commands.md#read-the-primary-alarm-destination-air-husky).
   Do not replace a destination you still depend on.
4. Trigger physical motion and check both local and cloud behavior. Each accepted
   upload turns on the local sensor or extends its 30-second hold; it does not
   retrigger an on-state. Turning off means no recent accepted upload, not that
   the camera reported clear. Availability means the listener bound successfully,
   not that the camera is online or sending.

The receiver is **not authenticated**. Use a trusted LAN, firewall the listener
to the camera where possible, and never port-forward it to the internet. Do not
rely on this sensor alone for security or safety. To opt out, restore the
camera's previous destination if you changed it and select **Disabled** in the
integration options. Other camera models, events and channels are not supported.

The integration needs an end-to-end test on a physical Air Husky before release.
Verify exact model discovery, the on/hold/off cycle, continued cloud motion,
reload, disable, and destination rollback on a test Home Assistant installation.
