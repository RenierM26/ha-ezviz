# Local devices without the EZVIZ cloud

Some EZVIZ devices built on the vendor's `ezDevSDK` — verified with the
**CS-T30 smart plug** (firmware V1.0.1 build 200806) — never open a control
port on the LAN. Instead they keep an encrypted MQTT session with the cloud:
an LBS on TCP 8666 authenticates them and redirects them to a DAS (TCP 8820).

A **local device** entry makes Home Assistant play both roles. The device
authenticates with keys derived from its serial number and printed
verification code, so no account, token or internet access is involved. State
changes, including presses of the physical button, are pushed immediately.

Cloud-account entries are unaffected: they never start the local server, and
a local entry never contacts EZVIZ.

## What you need

- The **serial number** (for example `Q12345678`) and the 6-character
  **verification code** from the device label.
- A router where you can redirect the device's LBS host name to Home Assistant.
- TCP ports **8666** and **8820** free on the Home Assistant host. All local
  devices share one listener pair.

## Setup

1. *Settings → Devices & services → Add integration → EZVIZ*, choose
   **Local device without cloud**.
2. Enter serial, verification code and the Home Assistant address that the
   device can reach (prefilled with the host's LAN address).
3. Redirect the device's LBS to that address, using one of the methods below. The device's
   LBS host is reported in its `devinfo` (`LbsDomain`); for EU devices it is
   `litedev.eu.ezvizlife.com`.
4. Power-cycle the device. Within seconds the relay and status-LED switches
   become available.

### Redirecting the LBS

Pick **one**:

- **DNS override (simplest).** Resolve the LBS host to Home Assistant on the DNS
  server the device uses, for example on OpenWrt:

  ```sh
  uci add_list dhcp.@dnsmasq[0].address='/litedev.eu.ezvizlife.com/192.168.1.10'
  uci commit dhcp && /etc/init.d/dnsmasq restart
  ```

  This affects *every* EZVIZ device using that DNS server. Devices that are not
  configured as local entries are refused (logged once per serial) and lose
  their cloud connection, which is harmless for devices that are already
  blocked from the internet.

- **Per-device NAT (when other EZVIZ devices must keep the cloud).** DNAT TCP
  8666 from the device's IP to Home Assistant and masquerade it, so replies
  return through the router. Example for `nftables` (device `192.168.1.50`,
  Home Assistant `192.168.1.10`):

  ```
  table ip ezviz_local {
    chain pre  { type nat hook prerouting  priority dstnat; ip saddr 192.168.1.50 tcp dport 8666 dnat to 192.168.1.10:8666; }
    chain post { type nat hook postrouting priority srcnat; ip saddr 192.168.1.50 ip daddr 192.168.1.10 tcp dport 8666 masquerade; }
  }
  ```

  Device and Home Assistant usually share a LAN bridge, so this is hairpin NAT.
  On OpenWrt with `net.bridge.bridge-nf-call-iptables=1` the firewall may drop
  such bridged, NATed traffic; check that the device really reaches port 8666
  (it becomes available within seconds) before relying on it.

You can then block the device's internet access entirely.

## How it recovers

The server keeps no keys on disk. After a Home Assistant restart the device's
reconnection is answered with "re-authenticate" (CONNACK `0x0B`); its saved-key
login is rejected with status 4, and it performs a fresh full authentication
automatically. Expect the device to be unavailable for a few seconds after a
restart.

## Troubleshooting

- *"refused <serial>"* in the log: an EZVIZ device without a local entry
  reached the server (usually because of a DNS override). Add it, or exclude
  it from the redirect.
- *"retransmitted … acknowledgement not accepted?"*: the device repeats its
  messages; please open an issue with the device model and firmware.
- Enable debug logging for `custom_components.ezviz_cloud` to see each
  authentication step and every device message topic.

## Limits

- Only on/off switches are exposed: the relay (`Type=14`) and the status LED
  (`Type=3`). Schedules and timers kept by the EZVIZ app are not available.
- Other `ezDevSDK` devices probably use the same transport but are untested.
- The device must not also be controlled through the cloud while redirected.
