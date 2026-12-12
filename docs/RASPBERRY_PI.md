# Raspberry Pi appliance

Target: **Raspberry Pi 3 Model B v1.2**, a 1920 × 480 HDMI strip, and Raspberry Pi OS Lite **64-bit** (Trixie). The Python/Pygame application talks directly to provider account endpoints. A Mac, browser, or coding CLI is not needed during normal operation.

First boot, standalone quota collection, the rotated 1920 × 480 display, app crash recovery, and graphical session shutdown have been verified on a Pi 3B and a physical strip panel. Reboot, network recovery, and long-running operation remain part of the acceptance checks below; reliable power is required.

## Hardware validation record (2026-09-05)

| Check | Result |
| --- | --- |
| OS and provisioning | Pi 3 Model B Rev 1.2, `aarch64`, Raspberry Pi OS Lite Trixie; cloud-init completed and Wi-Fi/SSH worked. |
| Independent collection | Live Claude five-hour, weekly, and Fable quotas; Codex/Spark windows and banked-reset metadata, with the Mac collector stopped. |
| Physical display | Panel advertises 480 × 1920 at 60 Hz on `HDMI-1`; clockwise rotation produces a 1920 × 480 desktop. Upright orientation and full-panel fit were confirmed physically. |
| Rotation persistence | Confirmed across graphical session restarts using the monitor configuration below. A full reboot remains untested. |
| App crash recovery | Forced termination restarted the app while preserving the same X server and landscape mode. |
| Session shutdown | Stopping LightDM stopped the session target and app; starting it again restored the dashboard. |
| GPIO3 power button (2026-09-25) | A momentary button on GPIO3/GND with `dtoverlay=gpio-shutdown` was physically tested: it requests a clean shutdown while running and wakes the Pi from halt. The button is in service. See the [Home Assistant guide](HOME_ASSISTANT.md#physical-wake-button-and-remote-power-on). |
| Power | Unresolved. Repeated undervoltage messages and `get_throttled=0x50005` were observed during commissioning. |

The display is usable, but unattended reliability is not established. The next checks are stable power, a cold boot with the Mac disconnected, physical network loss/recovery, and sustained operation across quota resets and token expiry.

## 1. Prepare the microSD

Use **Raspberry Pi Imager 2.x or newer** from the [official download page](https://www.raspberrypi.com/software/). Imager 1.x cannot apply customization to current Trixie images: it writes a valid OS image but uses the wrong initialization format, leaving the user, Wi-Fi, and SSH settings unapplied. See the [official compatibility documentation](https://github.com/raspberrypi/rpi-imager/blob/main/doc/os_customisation_formats.md). An image verification success alone does not verify first-boot customization.

Select Raspberry Pi 3, Raspberry Pi OS Lite (64-bit), and the intended microSD. Writing an image erases that entire card; identify its label and capacity first.

Configure:

- Hostname: `quota-strip`.
- Username: `quota`, with a password you choose.
- SSH with public-key authentication; add your computer's public key.
- Your actual timezone and keyboard layout.
- Ethernet, or your Wi-Fi credentials with the correct country setting.

Wi-Fi is sufficient for both setup and normal operation; Ethernet is optional. The Pi 3B supports **2.4 GHz Wi-Fi only**, so enable that band on the configured network. See Raspberry Pi's [wireless compatibility table](https://www.raspberrypi.com/documentation/computers/getting-started.html).

Write and verify the image, then insert the card into the Pi. Connect HDMI, networking, and a suitable micro-USB power supply. Allow several minutes for the first boot. Connect using the key configured in Imager:

```sh
ssh quota@quota-strip.local
```

If `.local` discovery is unavailable, use the Pi's address from your router. Keep the Mac's private SSH key on the Mac.

Before the dashboard is installed, a `quota-strip login:` console prompt is normal. You can proceed over SSH without signing in on the HDMI console. SSH may not be ready immediately; allow first-boot setup to complete and check `cloud-init status` once connected.

### Imager CLI on macOS

Imager's graphical window and `--cli` process are separate; the GUI does not display a command-line write's progress. `Writing: 100%` is not completion: wait for image verification, OS customization, and the final `Write successful` result. Verify the boot configuration before ejecting the card.

During commissioning, Imager 2.0.11.1's CLI stalled at `Unmounting drive...`: its disk worker waited for a macOS callback while Qt used the Unix event dispatcher. Setting `QT_EVENT_DISPATCHER_CORE_FOUNDATION=1` for the Imager command selected the supported macOS dispatcher and allowed writing and verification to complete. This finding applies to that observed version; see the [Qt dispatcher source](https://github.com/qt/qtbase/blob/6.9/src/corelib/thread/qthread_unix.cpp).

Keep cloud-init provisioning files outside the checkout: they contain the Wi-Fi configuration, password hash, and SSH authorized key. Do not commit the card image, provisioning files, or flash logs.

## 2. Install the dashboard

On the Pi:

```sh
sudo apt-get update
sudo apt-get install -y git
git clone https://github.com/marciogranzotto/quota-strip.git
cd quota-strip
sudo ./setup-pi.sh
```

The installer uses distribution packages for Python, Pygame, fonts, Xorg, LightDM, and the systemd user session. It installs an explicit list of application files under `/opt/quota-strip`, configures LightDM to sign the appliance user into the dashboard, and installs a systemd user service to restart the app after an exit or crash. A separate session target stays active while the app restarts, so a crash does not return to the login screen; stopping the graphical session also stops the app. It does not copy checkout credentials or change HDMI timings. It stops the graphical session while updating and leaves it stopped until sign-in is ready.

## 3. Sign in as the appliance user

Run these **without sudo**:

```sh
python3 /opt/quota-strip/quota_auth.py claude
python3 /opt/quota-strip/quota_auth.py codex
```

Follow the browser links from your phone or computer. Claude's terminal flow asks for the returned `code#state` with hidden input; Codex uses a short device code. Credentials are stored with mode `0600` under the appliance user's `~/.config/quota-strip`. Never put them in Git or share the token files. Token renewal is automatic until the provider ends the sign-in itself. The panel then keeps its last reading, marked `STALE`, and shows **Sign-in expired: run quota_auth.py** followed by the account. Sign that account in again and restart the dashboard so it fetches immediately:

```sh
python3 /opt/quota-strip/quota_auth.py claude2   # the account named on the panel
systemctl --user restart quota-strip.service
```

From another computer, use `ssh -t` so the hidden prompt has a terminal. The link signs in whichever account the browser is using, so with two Claude accounts open it in a private window.

To show a second Claude account, sign it in as `claude2` (log in with that account in the browser) and list it in `~/.config/quota-strip/display.env`:

```sh
python3 /opt/quota-strip/quota_auth.py claude2
echo 'QUOTA_ACCOUNTS=claude,claude2,codex' >> ~/.config/quota-strip/display.env
systemctl --user restart quota-strip.service
```

This is a separate sign-in from any made on the Mac (for example through cswap), so the two never share a rotating refresh token.

To move an existing Quota Strip installation between devices, transfer **only its dedicated** `claude-auth.json`, `claude2-auth.json` (if used) and `codex-auth.json` privately over SSH, with both displays stopped. Do not copy Claude Code or Codex CLI credentials. Treat this as a move: do not run two collectors with the same rotating refresh token. Alternatively, sign in separately on the Pi and leave the Mac's session independent.

## 4. Start and inspect

```sh
sudo systemctl restart lightdm
systemctl --user status quota-strip.service
systemctl --user is-active quota-strip-session.target
journalctl --user -u quota-strip.service -n 50 --no-pager
```

The dashboard should appear on HDMI and start automatically after reboot. It polls providers independently. During network failures, it retains visibly stale readings and backs off; after reconnection, it replaces them with fresh data. It can boot offline and show cached data while retrying.

Settings are in `~/.config/quota-strip/display.env`, initially populated from the Pi's system timezone. For example:

```ini
QUOTA_TIMEZONE=Europe/London
```

After changing settings:

```sh
systemctl --user restart quota-strip.service
```

To pause the app, use `systemctl --user stop quota-strip.service`; resume it with `systemctl --user start quota-strip.service`. To stop or start the entire graphical session, use `sudo systemctl stop lightdm` or `sudo systemctl start lightdm`. In appliance mode, closing the app or pressing Q restarts it after five seconds.

## 5. Verify the HDMI mode

Start with the panel's advertised EDID mode. In the display session, `xrandr --query` lists modes. From SSH, obtain the display and authority paths with `systemctl --user show-environment`, and supply those values to `xrandr`; do not change X access controls.

If the panel advertises 1920 × 480 but another mode is selected, select that existing mode with `xrandr --output <connector> --mode 1920x480`, then make the setting persistent once confirmed. If it does not advertise the mode, obtain the manufacturer's timing specifications before forcing custom timings. Current Raspberry Pi OS uses KMS configuration; legacy `hdmi_cvt` recipes should not be applied blindly. See [Raspberry Pi display configuration](https://www.raspberrypi.com/documentation/computers/configuration.html).

Some strip panels advertise their native mode as **480 × 1920**, even when mounted horizontally. Use that native mode and rotate it instead of creating a custom timing:

```sh
xrandr --output <connector> --mode 480x1920 --rotate right
```

Choose `right` for clockwise rotation or `left` for counterclockwise rotation. Confirm the picture is upright and `xrandr --query` reports a 1920 × 480 desktop. On this dedicated, single-display appliance, save the confirmed orientation in `/etc/X11/xorg.conf.d/90-quota-strip-monitor.conf`:

```conf
Section "Monitor"
    Identifier "HDMI-1"
    Option "PreferredMode" "480x1920"
    Option "Rotate" "right"
EndSection
```

The `Identifier` must match the connector reported by `xrandr` (`HDMI-1` in this example), so Xorg applies the section to that output before the dashboard starts. Restart LightDM to apply changes. This rotates the graphical session; the text boot console retains its own orientation. See the [Xorg monitor configuration reference](https://www.x.org/releases/current/doc/man/man5/xorg.conf.5.xhtml).

## Power checks

Repeated `Undervoltage detected!` console messages indicate a power problem, even if Wi-Fi and SSH work. Inspect `vcgencmd get_throttled`: bit 0 means undervoltage is active and bit 2 means throttling is active; bits 16 and 18 retain the corresponding history since boot. Check both the adapter and the micro-USB cable, and shut down cleanly before changing the power connection. See [Raspberry Pi power supply guidance](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html#power-supply).

A multi-port charger's total wattage does not establish the voltage delivered through the Pi's particular port and cable. Use `sudo poweroff` before changing the power connection. After restarting with a different supply or cable, check for active undervoltage under normal dashboard operation before repeating the reboot and network tests. A working dashboard alone is not evidence that the power issue is resolved.

## Acceptance checks on the Pi

1. Confirm `uname -m` is `aarch64` and `/proc/device-tree/model` identifies the expected Pi 3B.
2. Confirm Claude's five-hour, weekly, and Fable meters; Codex's returned windows; and the reset-bank count/expiry against account usage pages.
3. Reboot with the Mac disconnected. The native dashboard must return by itself at 1920 × 480.
4. Interrupt the Pi's network. Readings must become stale without disappearing or becoming zero. Reconnect and verify automatic recovery.
5. Kill the dashboard process and confirm systemd restarts it. Inspect `NRestarts` using `systemctl --user show quota-strip.service -p NRestarts`. Confirm the session target stays active and Xorg does not restart or return to a login screen. Separately stop LightDM and allow the configured stop timeout for both the target and app to become inactive, then start LightDM again.
6. Leave it running across quota resets and token expiry. Inspect memory/CPU use and logs, and confirm no repeated sign-in prompts or tight request loops.

## Updates

```sh
cd ~/quota-strip
git pull --ff-only
sudo ./setup-pi.sh
sudo systemctl restart lightdm
```

Credentials and display settings remain in the appliance user's configuration directory.

## Optional Home Assistant controls

Use the [Home Assistant setup guide](HOME_ASSISTANT.md) to add an MQTT display switch and reboot/shutdown buttons. The optional controller is a separate service; it keeps operating when the dashboard is stopped.
