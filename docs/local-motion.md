# LAN local motion (unreleased)

Configuring an alarm-upload destination via the TCP **8000** command service is
a standard Hikvision/EZVIZ feature on mains-powered cameras that expose it.
Home Assistant offers opt-in **Local motion** for mains camera candidates in
your EZVIZ account, not just the Air Husky. It does not probe port 8000, detect
support automatically, or write to the camera. Battery cameras and doorbells
are not offered.

**Tested on Air Husky (CS-CV310-A0-1B2WFR).** TCP 8000 is the camera's
configuration port, not the receiver port, and does not guarantee a compatible
upload format. The current SDK accepts the observed channel-1 motion format;
other models must be verified individually. Unsupported uploads are ignored.
One camera can be selected per account entry. Cloud login and initial inventory
are still required, and existing cloud motion is unchanged.

1. Use stable, private IPv4 addresses for Home Assistant and the camera (for
   example, DHCP reservations). In the EZVIZ integration's **Configure →
   Local motion**, select the camera, enter both addresses and choose an unused
   TCP port (default **7200**). The bind address must exist on the host/interface
   visible to Home Assistant; container deployments must make the endpoint
   reachable from the camera. Each enabled account needs a distinct endpoint.
2. Check that the **Local motion** sensor is available before redirecting any
   traffic. If it is unavailable, check the address and port and reload the
   integration. The menu is offered when the account reports a mains
   camera candidate or has saved local-motion options.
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
integration options. Other event types and channels are not supported.

The Air Husky test does not qualify other models. When validating another
camera, check the on/hold/off cycle, continued cloud motion, reload, disable,
and destination rollback.
