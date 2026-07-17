#!/usr/bin/env python3
"""
wifi.py - Linux WiFi Hotspot Manager (STA + AP concurrent mode)

Automates what we debugged manually:
  - checks/installs dependencies (hostapd, dnsmasq, iw, iptables)
  - creates a virtual AP interface (ap0) tied to your existing wlan0
  - matches the AP channel to whatever channel wlan0 is currently on
  - configures hostapd + dnsmasq
  - opens the needed UFW ports on ap0 (DHCP/DNS)
  - adds NAT/forwarding (MASQUERADE) so ap0 clients route out via wlan0
  - can start / stop / check status / show help

USAGE:
    sudo python3 wifi.py --start     # set up + start hotspot
    sudo python3 wifi.py --stop      # stop hotspot (interfaces/rules removed, packages kept)
    sudo python3 wifi.py --status    # show current state
    sudo python3 wifi.py --help      # usage

CONFIG:
    First run creates /etc/wifi-hotspot/hotspot.conf with default
    SSID/password. Edit that file (or answer the prompt on first run)
    to set your own hotspot name and password before/after running.
"""

import argparse
import configparser
import os
import re
import shutil
import subprocess
import sys
import time

CONF_DIR = "/etc/wifi-hotspot"
CONF_FILE = os.path.join(CONF_DIR, "hotspot.conf")
HOSTAPD_CONF = os.path.join(CONF_DIR, "hostapd_ap0.conf")
DNSMASQ_CONF = os.path.join(CONF_DIR, "dnsmasq_ap0.conf")
PID_FILE = os.path.join(CONF_DIR, "hostapd.pid")
STATE_FILE = os.path.join(CONF_DIR, "state")

AP_IFACE = "ap0"
STA_IFACE_DEFAULT = "wlan0"
AP_IP = "192.168.50.1"
AP_SUBNET = "192.168.50.0/24"
DHCP_RANGE_START = "192.168.50.10"
DHCP_RANGE_END = "192.168.50.100"

DEFAULT_SSID = "MyHotspot"
DEFAULT_PASSWORD = "changeme123"

REQUIRED_PACKAGES = {
    "hostapd": "hostapd",
    "dnsmasq": "dnsmasq",
    "iw": "iw",
    "iptables": "iptables",
}


def run(cmd, check=True, capture=False, quiet=False):
    """Run a shell command, optionally capturing output."""
    if not quiet:
        print(f"  $ {cmd}")
    result = subprocess.run(
        cmd, shell=True, text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )
    if check and result.returncode != 0:
        out = result.stdout if capture else ""
        raise RuntimeError(f"Command failed ({result.returncode}): {cmd}\n{out}")
    return result.stdout.strip() if capture else None


def require_root():
    if os.geteuid() != 0:
        print("This script must be run as root (use sudo). Exiting.")
        sys.exit(1)


def command_exists(cmd):
    return shutil.which(cmd) is not None


def detect_pkg_manager():
    for mgr, install_cmd in [
        ("apt-get", "apt-get install -y"),
        ("dnf", "dnf install -y"),
        ("yum", "yum install -y"),
        ("pacman", "pacman -S --noconfirm"),
        ("zypper", "zypper install -y"),
    ]:
        if command_exists(mgr):
            return mgr, install_cmd
    return None, None


def ensure_dependencies():
    print("\n[1/8] Checking dependencies...")
    missing = []
    for binary in REQUIRED_PACKAGES:
        if not command_exists(binary):
            missing.append(binary)

    if not missing:
        print("      All dependencies already installed.")
        return

    print(f"      Missing: {', '.join(missing)} -- attempting install...")
    mgr, install_cmd = detect_pkg_manager()
    if not mgr:
        print("      Could not detect a package manager. Please install manually:")
        print(f"      {', '.join(REQUIRED_PACKAGES[b] for b in missing)}")
        sys.exit(1)

    pkgs = " ".join(REQUIRED_PACKAGES[b] for b in missing)
    if mgr == "apt-get":
        run("apt-get update -y", check=False)
    run(f"{install_cmd} {pkgs}")

    still_missing = [b for b in missing if not command_exists(b)]
    if still_missing:
        print(f"      Failed to install: {', '.join(still_missing)}. Please install manually.")
        sys.exit(1)
    print("      Dependencies installed.")


def load_or_create_config():
    print("\n[2/8] Loading configuration...")
    os.makedirs(CONF_DIR, exist_ok=True)
    cfg = configparser.ConfigParser()

    if os.path.exists(CONF_FILE):
        cfg.read(CONF_FILE)
        print(f"      Using existing config at {CONF_FILE}")
    else:
        print(f"      No config found -- creating {CONF_FILE}")
        print("      Configure your hotspot name and password below")
        print("      (or edit the file directly later and re-run --start).\n")
        ssid = input(f"      Hotspot SSID [{DEFAULT_SSID}]: ").strip() or DEFAULT_SSID
        password = input(f"      Hotspot password (min 8 chars) [{DEFAULT_PASSWORD}]: ").strip() or DEFAULT_PASSWORD
        sta_iface = input(f"      Upstream WiFi interface [{STA_IFACE_DEFAULT}]: ").strip() or STA_IFACE_DEFAULT

        cfg["hotspot"] = {
            "ssid": ssid,
            "password": password,
            "sta_interface": sta_iface,
        }
        with open(CONF_FILE, "w") as f:
            cfg.write(f)
        print(f"      Saved config to {CONF_FILE}")
        print(f"      (edit this file any time to change SSID/password/interface)")

    ssid = cfg["hotspot"].get("ssid", DEFAULT_SSID)
    password = cfg["hotspot"].get("password", DEFAULT_PASSWORD)
    sta_iface = cfg["hotspot"].get("sta_interface", STA_IFACE_DEFAULT)

    if len(password) < 8:
        print("      WARNING: password is shorter than 8 chars; WPA2 requires >= 8. Using default.")
        password = DEFAULT_PASSWORD

    return ssid, password, sta_iface


def get_current_channel(sta_iface):
    print(f"\n[3/8] Detecting current WiFi channel on {sta_iface}...")
    out = run(f"iw dev {sta_iface} info", capture=True, quiet=True)
    match = re.search(r"channel (\d+)", out)
    if not match:
        print(f"      Could not detect channel -- is {sta_iface} connected to a network?")
        print("      Defaulting to channel 1.")
        return 1
    channel = int(match.group(1))
    print(f"      {sta_iface} is on channel {channel}")
    return channel


def teardown_ap_interface():
    # Capture output so harmless "No such device" (when ap0 doesn't exist yet)
    # doesn't get printed to the terminal and look like a real error.
    run(f"iw dev {AP_IFACE} del", check=False, capture=True, quiet=True)


def setup_ap_interface(sta_iface):
    print(f"\n[4/8] Creating virtual AP interface ({AP_IFACE})...")
    teardown_ap_interface()
    run(f"iw dev {sta_iface} interface add {AP_IFACE} type __ap")

    out = run(f"iw dev {AP_IFACE} info", capture=True, quiet=True)
    if "type AP" not in out:
        raise RuntimeError(
            f"{AP_IFACE} did not come up as type AP. Your WiFi driver may not "
            "support AP mode from this interface. Output:\n" + out
        )

    run(f"ip link set {AP_IFACE} up")
    run(f"ip addr flush dev {AP_IFACE}", check=False)
    run(f"ip addr add {AP_IP}/24 dev {AP_IFACE}")
    print(f"      {AP_IFACE} is up with IP {AP_IP}")


def write_hostapd_conf(ssid, password, channel):
    print("\n[5/8] Writing hostapd configuration...")
    content = f"""interface={AP_IFACE}
driver=nl80211
ssid={ssid}
hw_mode=g
channel={channel}
beacon_int=100
wpa=2
wpa_passphrase={password}
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
"""
    with open(HOSTAPD_CONF, "w") as f:
        f.write(content)
    print(f"      Wrote {HOSTAPD_CONF} (SSID={ssid}, channel={channel})")


def write_dnsmasq_conf():
    print("\n[6/8] Writing dnsmasq configuration...")
    content = f"""interface={AP_IFACE}
bind-interfaces
listen-address={AP_IP}
dhcp-range={DHCP_RANGE_START},{DHCP_RANGE_END},12h
"""
    with open(DNSMASQ_CONF, "w") as f:
        f.write(content)
    print(f"      Wrote {DNSMASQ_CONF}")


def kill_conflicting_processes():
    # Kill anything we started ourselves in a previous run
    run("pkill -f 'hostapd .*hostapd_ap0.conf'", check=False, quiet=True)
    run(f"pkill -f 'dnsmasq -C {DNSMASQ_CONF}'", check=False, quiet=True)

    # Also kill ANY dnsmasq bound to our AP IP, regardless of which config
    # path started it -- covers leftover instances from manual testing or
    # older script versions that used a different config path.
    out = run(f"ss -tulpn 2>/dev/null | grep '{AP_IP}:53\\|{AP_IP}:67'", check=False, capture=True, quiet=True)
    if out:
        pids = set(re.findall(r'pid=(\d+)', out))
        for pid in pids:
            run(f"kill -9 {pid}", check=False, quiet=True)
            print(f"      Killed leftover process bound to {AP_IP} (pid {pid})")

    time.sleep(1)


def start_hostapd():
    print("\n[7/8] Starting hostapd...")
    run(f"hostapd -B -P {PID_FILE} {HOSTAPD_CONF}")
    time.sleep(1)
    out = run(f"iw dev {AP_IFACE} info", capture=True, quiet=True)
    if "type AP" not in out:
        raise RuntimeError("hostapd did not bring up the AP correctly.")
    print("      hostapd running (AP-ENABLED)")


def start_dnsmasq():
    print("      Starting dnsmasq...")
    run(f"dnsmasq -C {DNSMASQ_CONF}")
    print("      dnsmasq running")


def configure_firewall(sta_iface):
    print("\n[8/8] Configuring firewall + NAT/forwarding rules...")

    if command_exists("ufw"):
        run(f"ufw allow in on {AP_IFACE}", check=False)
        run(f"ufw route allow in on {AP_IFACE} out on {sta_iface}", check=False)
        run("ufw reload", check=False)
        print("      UFW rules added for AP interface")

    run("sysctl -w net.ipv4.ip_forward=1")

    # Remove any pre-existing rules we may have added before, to avoid duplicates
    run(f"iptables -t nat -D POSTROUTING -o {sta_iface} -j MASQUERADE", check=False, quiet=True)
    run(f"iptables -D FORWARD -i {AP_IFACE} -o {sta_iface} -j ACCEPT", check=False, quiet=True)
    run(f"iptables -D FORWARD -i {sta_iface} -o {AP_IFACE} -m state --state RELATED,ESTABLISHED -j ACCEPT",
        check=False, quiet=True)

    run(f"iptables -t nat -A POSTROUTING -o {sta_iface} -j MASQUERADE")
    run(f"iptables -A FORWARD -i {AP_IFACE} -o {sta_iface} -j ACCEPT")
    run(f"iptables -A FORWARD -i {sta_iface} -o {AP_IFACE} -m state --state RELATED,ESTABLISHED -j ACCEPT")
    print("      NAT/forwarding rules active")


def write_state(sta_iface):
    with open(STATE_FILE, "w") as f:
        f.write(f"sta_interface={sta_iface}\n")
        f.write(f"started_at={time.time()}\n")


def read_state():
    state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            for line in f:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    state[k] = v
    return state


def cmd_start():
    require_root()
    print("=" * 60)
    print(" WiFi Hotspot Manager -- starting")
    print("=" * 60)

    ensure_dependencies()
    ssid, password, sta_iface = load_or_create_config()

    if not command_exists("iw") or sta_iface not in run("iw dev", capture=True, quiet=True):
        print(f"\nERROR: interface '{sta_iface}' not found. Edit {CONF_FILE} "
              f"and set sta_interface to your real WiFi interface name (check with 'iw dev').")
        sys.exit(1)

    channel = get_current_channel(sta_iface)
    kill_conflicting_processes()
    setup_ap_interface(sta_iface)
    write_hostapd_conf(ssid, password, channel)
    write_dnsmasq_conf()
    start_hostapd()
    start_dnsmasq()
    configure_firewall(sta_iface)
    write_state(sta_iface)

    print("\n" + "=" * 60)
    print(" Hotspot is live!")
    print(f"   SSID:     {ssid}")
    print(f"   Password: {password}")
    print(f"   Gateway:  {AP_IP}")
    print(f"   Sharing internet from: {sta_iface}")
    print("=" * 60)
    print(f"\n To change the name/password, edit {CONF_FILE} then re-run --start.")
    print(" To stop:  sudo python3 wifi.py --stop")


def cmd_stop():
    require_root()
    print("=" * 60)
    print(" WiFi Hotspot Manager -- stopping")
    print("=" * 60)

    state = read_state()
    sta_iface = state.get("sta_interface", STA_IFACE_DEFAULT)

    print("\nStopping hostapd and dnsmasq...")
    kill_conflicting_processes()

    print("Removing NAT/forwarding rules...")
    run(f"iptables -t nat -D POSTROUTING -o {sta_iface} -j MASQUERADE", check=False, quiet=True)
    run(f"iptables -D FORWARD -i {AP_IFACE} -o {sta_iface} -j ACCEPT", check=False, quiet=True)
    run(f"iptables -D FORWARD -i {sta_iface} -o {AP_IFACE} -m state --state RELATED,ESTABLISHED -j ACCEPT",
        check=False, quiet=True)

    print(f"Removing virtual interface {AP_IFACE}...")
    teardown_ap_interface()

    print("\nHotspot stopped. Packages and config files were kept")
    print(f"(config at {CONF_FILE}) -- run --start again any time to bring it back up.")


def cmd_status():
    print("=" * 60)
    print(" WiFi Hotspot Manager -- status")
    print("=" * 60)

    hostapd_running = run("pgrep -f 'hostapd .*hostapd_ap0.conf'", check=False, capture=True, quiet=True)
    dnsmasq_running = run(f"pgrep -f 'dnsmasq -C {DNSMASQ_CONF}'", check=False, capture=True, quiet=True)
    iface_exists = run(f"iw dev {AP_IFACE} info", check=False, capture=True, quiet=True)

    print(f"\n hostapd running:   {'YES' if hostapd_running else 'no'}")
    print(f" dnsmasq running:   {'YES' if dnsmasq_running else 'no'}")
    print(f" {AP_IFACE} exists:      {'YES' if iface_exists else 'no'}")

    if os.path.exists(CONF_FILE):
        cfg = configparser.ConfigParser()
        cfg.read(CONF_FILE)
        ssid = cfg["hotspot"].get("ssid", "?")
        sta_iface = cfg["hotspot"].get("sta_interface", "?")
        print(f" Configured SSID:   {ssid}")
        print(f" Upstream iface:    {sta_iface}")
    else:
        print(" No config file yet -- run --start to create one.")


def print_help():
    print(__doc__)


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--start", action="store_true", help="set up and start the hotspot")
    parser.add_argument("--stop", action="store_true", help="stop the hotspot (keeps config/packages)")
    parser.add_argument("--status", action="store_true", help="show current hotspot status")
    parser.add_argument("--help", action="store_true", help="show this help message")
    args = parser.parse_args()

    if args.help or not any([args.start, args.stop, args.status]):
        print_help()
        return

    try:
        if args.start:
            cmd_start()
        elif args.stop:
            cmd_stop()
        elif args.status:
            cmd_status()
    except RuntimeError as e:
        print(f"\nERROR: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        sys.exit(1)


if __name__ == "__main__":
    main()
