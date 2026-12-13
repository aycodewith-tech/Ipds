#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ipds.py - Interactive Python Data & Diagnostics Suite  (Wi-Fi + Network + Tools)

A single-file, stdlib-only terminal app for Android/Termux (also runs on Linux/macOS).

Run:
    python3 ipds.py                 interactive menu
    python3 ipds.py --help          show CLI help
    python3 ipds.py <command>       run one command, e.g.
        ipds data      (alias: wifi-info)    live Wi-Fi connection details
        ipds scan      (alias: wifi-scan)    nearby networks
        ipds wifi-off                        turn Wi-Fi off (needs termux-api)
        ipds wifi-on                         turn Wi-Fi on  (needs termux-api)
        ipds quality                         signal quality + advice
        ipds monitor   [--seconds N]         signal monitor w/ alerts
        ipds ip        (alias: public-ip)    public IP + geolocation
        ipds dns       [--domain d]          DNS latency per resolver
        ipds latency   [--host h]            ping latency stats
        ipds trace     [--host h]            traceroute
        ipds ports     [--host h] [--range a-b]  TCP port scan
        ipds lan                             discover LAN hosts
        ipds subnet    [--cidr a.b.c.d/n]    subnet calculator
        ipds mac       [--mac aa:bb:..]      MAC vendor lookup
        ipds headers   [--url u]             HTTP headers viewer
        ipds report    [--out file]          JSON diagnostic report
        ipds sys       (alias: tools)        installed tool check

Only the Python standard library is used. Android-specific features use
`termux-api` commands when available and degrade gracefully elsewhere.
"""

import argparse
import concurrent.futures
import datetime as _dt
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import string
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# Constants / configuration
# ---------------------------------------------------------------------------

APP_NAME = "ipds"
APP_VERSION = "1.0.0"
APP_FULLNAME = "Interactive Python Data & Diagnostics Suite"

IS_ANDROID = "ANDROID_ROOT" in os.environ or "com.termux" in sys.prefix
IS_TERMUX = "com.termux" in sys.prefix or "TERMUX_VERSION" in os.environ

LOOPBACK_IFACES = {"lo", "lo0", "loopback"}
VIRTUAL_IFACE_HINTS = (
    "docker", "veth", "br-", "virbr", "tun", "tap", "wg", "tailscale",
    "zt", "utun", "dummy", "ifb", "rmnet_ipc", "ccmni", "dummy0",
)

RSSI_GOOD = -60
RSSI_FAIR = -70
RSSI_WEAK = -80

JSON_SAFE_CACHE_PATH = os.path.join(tempfile.gettempdir(), "ipds_mac_vendors.json")


# ---------------------------------------------------------------------------
# Terminal colour helpers
# ---------------------------------------------------------------------------

class C:
    """ANSI colour codes, disabled automatically when not a TTY or NO_COLOR set."""

    enabled = True
    _codes = {
        "reset": "\033[0m",
        "bold": "\033[1m",
        "dim": "\033[2m",
        "italic": "\033[3m",
        "underline": "\033[4m",
        "red": "\033[31m",
        "green": "\033[32m",
        "yellow": "\033[33m",
        "blue": "\033[34m",
        "magenta": "\033[35m",
        "cyan": "\033[36m",
        "white": "\033[37m",
        "grey": "\033[90m",
        "bred": "\033[91m",
        "bgreen": "\033[92m",
        "byellow": "\033[93m",
        "bblue": "\033[94m",
        "bmagenta": "\033[95m",
        "bcyan": "\033[96m",
    }

    @classmethod
    def disable(cls):
        cls.enabled = False

    @classmethod
    def get(cls, name):
        if not cls.enabled:
            return ""
        return cls._codes.get(name, "")


def colorize(text, color=None, bold=False, dim=False):
    if not C.enabled:
        return str(text)
    prefix = ""
    if bold:
        prefix += C.get("bold")
    if dim:
        prefix += C.get("dim")
    if color:
        prefix += C.get(color)
    if not prefix:
        return str(text)
    return prefix + str(text) + C.get("reset")


def color_for_rssi(rssi):
    try:
        rssi = int(rssi)
    except (TypeError, ValueError):
        return None
    if rssi >= RSSI_GOOD:
        return "green"
    if rssi >= RSSI_FAIR:
        return "cyan"
    if rssi >= RSSI_WEAK:
        return "yellow"
    return "red"


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

BOX = {
    "tl": "\u2554", "tr": "\u2557", "bl": "\u255a", "br": "\u255d",
    "h": "\u2550", "v": "\u2551", "ml": "\u2560", "mr": "\u2563",
    "tt": "\u2566", "bt": "\u2569", "x": "\u256c",
}

LIGHT_BOX = {
    "tl": "\u250c", "tr": "\u2510", "bl": "\u2514", "br": "\u2518",
    "h": "\u2500", "v": "\u2502", "ml": "\u251c", "mr": "\u2524",
}


def terminal_width(default=78):
    try:
        return shutil.get_terminal_size((default, 24)).columns
    except Exception:
        return default


def visible_len(text):
    return len(re.sub(r"\033\[[0-9;]*m", "", str(text)))


def pad(text, width, align="left"):
    text = str(text)
    gap = max(0, width - visible_len(text))
    if align == "right":
        return " " * gap + text
    if align == "center":
        left = gap // 2
        return " " * left + text + " " * (gap - left)
    return text + " " * gap


def title(text, width=None):
    width = width or terminal_width()
    width = max(20, min(width, 78))
    inner = width - 2
    line = BOX["tl"] + BOX["h"] * inner + BOX["tr"]
    body = BOX["v"] + pad(" " + text, inner) + BOX["v"]
    foot = BOX["bl"] + BOX["h"] * inner + BOX["br"]
    return "\n".join([line, body, foot])


def section(text):
    w = max(20, min(terminal_width(), 78))
    label = " " + colorize(text, "bcyan", bold=True) + " "
    fill = max(0, w - visible_len(label) - 4)
    return colorize("\u2500\u2500", "grey") + label + colorize("\u2500" * fill, "grey")


def rule(glyph="\u2500", ch="grey"):
    w = max(20, min(terminal_width(), 78))
    return colorize(glyph * w, ch)


def kv(key, value, width=22):
    k = pad(key, width)
    return "  " + colorize(k, "grey") + " " + str(value)


def bullet(text, color="grey"):
    return "  " + colorize("\u2022", color) + " " + str(text)


def ok(text):
    return "  " + colorize("[\u2713]", "green") + " " + str(text)


def warn(text):
    return "  " + colorize("[!]", "yellow") + " " + str(text)


def err(text):
    return "  " + colorize("[\u2717]", "red") + " " + str(text)


def info(text):
    return "  " + colorize("[i]", "blue") + " " + str(text)


def which(name):
    return shutil.which(name)


def have(cmd):
    return which(cmd) is not None


def run(cmd, timeout=15, input_text=None, check=False):
    """Run a command, returning (exit_code, stdout, stderr). Never raises on nonzero."""
    if isinstance(cmd, str):
        argv = cmd.split()
    else:
        argv = list(cmd)
    try:
        proc = subprocess.run(
            argv,
            input=input_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            text=True,
            errors="replace",
        )
        if check and proc.returncode != 0:
            return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "command not found: %s" % argv[0]
    except subprocess.TimeoutExpired:
        return 124, "", "timed out after %ss" % timeout
    except Exception as exc:  # pragma: no cover - defensive
        return 1, "", str(exc)


def run_json(cmd, timeout=20):
    code, out, err = run(cmd, timeout=timeout)
    if not out:
        return None, err or ("exit %d" % code)
    try:
        return json.loads(out), None
    except ValueError:
        return None, "could not parse JSON output"


def human_bytes(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0:
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f PB" % n


def fmt_mac(mac):
    mac = re.sub(r"[^0-9a-fA-F]", "", str(mac)).lower()
    if len(mac) != 12:
        return str(mac)
    return ":".join(mac[i:i + 2] for i in range(0, 12, 2))


def is_private_ip(ip):
    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def now_str():
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def confirm(question, default=False):
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        ans = input(question + suffix).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    if not ans:
        return default
    return ans in ("y", "yes")


def pause(msg="Press Enter to continue"):
    try:
        input(colorize(msg + " ...", "grey"))
    except (EOFError, KeyboardInterrupt):
        print()


# ---------------------------------------------------------------------------
# Wi-Fi backend (Android/termux-api first, Linux fallbacks second)
# ---------------------------------------------------------------------------

class WifiError(Exception):
    pass


def _termux_wifi_available():
    return have("termux-wifi-connectioninfo")


def termux_connection_info():
    """Return dict from termux-wifi-connectioninfo or raise WifiError."""
    payload, error = run_json(["termux-wifi-connectioninfo"], timeout=20)
    if payload is None:
        raise WifiError(error or "termux-wifi-connectioninfo returned nothing")
    if isinstance(payload, dict) and payload.get("error"):
        message = str(payload.get("error"))
        if "not allowed" in message.lower() or "permission" in message.lower():
            message += "  (grant Location permission to Termux:API)"
        raise WifiError(message)
    if not isinstance(payload, dict):
        raise WifiError("unexpected payload from termux-wifi-connectioninfo")
    return payload


def termux_scan_info():
    payload, error = run_json(["termux-wifi-scaninfo"], timeout=45)
    if payload is None:
        raise WifiError(error or "termux-wifi-scaninfo returned nothing")
    if isinstance(payload, dict) and payload.get("error"):
        message = str(payload.get("error"))
        if "not allowed" in message.lower():
            message += "  (grant Location permission to Termux:API)"
        raise WifiError(message)
    if not isinstance(payload, list):
        raise WifiError("unexpected payload from termux-wifi-scaninfo")
    return payload


def linux_wifi_info():
    """Best-effort Wi-Fi info on Linux via iw / iwconfig / nmcli."""
    result = {}
    iface = None
    code, out, _ = run(["sh", "-c", "ls /sys/class/net 2>/dev/null"], timeout=5)
    candidates = [x for x in out.split() if x.startswith(("wlan", "wl", "wlp", "wifi"))]
    if not candidates:
        raise WifiError("no wireless interface found")
    iface = candidates[0]
    result["interface"] = iface

    if have("iw"):
        code, out, _ = run(["iw", "dev", iface, "link"], timeout=6)
        if code == 0 and "Connected to" in out:
            m = re.search(r"Connected to ([0-9a-f:]{17})", out)
            if m:
                result["bssid"] = fmt_mac(m.group(1))
            m = re.search(r"SSID:\s*(.+)", out)
            if m:
                result["ssid"] = m.group(1).strip()
            m = re.search(r"freq:\s*([0-9.]+)", out)
            if m:
                freq = float(m.group(1))
                result["frequency"] = int(freq * 1000) if freq < 100 else int(freq)
            m = re.search(r"signal:\s*(-?[0-9.]+)\s*dBm", out)
            if m:
                result["rssi"] = int(float(m.group(1)))
            m = re.search(r"tx bitrate:\s*([0-9.]+)\s*MBit/s", out)
            if m:
                result["link_speed_mbps"] = int(float(m.group(1)))
    if have("iwconfig") and "ssid" not in result:
        code, out, _ = run(["iwconfig", iface], timeout=6)
        m = re.search(r'ESSID:"([^"]*)"', out)
        if m:
            result["ssid"] = m.group(1)
        m = re.search(r"Access Point:\s*([0-9A-Fa-f:]{17})", out)
        if m:
            result["bssid"] = fmt_mac(m.group(1))
        m = re.search(r"Signal level[=:]\s*(-?\d+)", out)
        if m:
            result["rssi"] = int(m.group(1))
    if not result.get("ssid"):
        raise WifiError("not connected to a Wi-Fi network")
    return result


def get_wifi_info():
    """Unified Wi-Fi connection info dict (keys vary by platform)."""
    errors = []
    if _termux_wifi_available():
        try:
            return termux_connection_info()
        except WifiError as exc:
            errors.append(str(exc))
    if IS_ANDROID and have("cmd"):
        # `cmd wifi status` exists on Android 10+ without root for some fields
        code, out, _ = run(["cmd", "wifi", "status"], timeout=8)
        if code == 0 and out:
            data = {"source": "adb-shell:cmd wifi status"}
            m = re.search(r'Wifi is enabled', out)
            data["supplicant_state"] = "completed" if m else "disabled"
            m = re.search(r'SSID:\s*"?([^",]+)"?', out)
            if m:
                data["ssid"] = m.group(1).strip()
            m = re.search(r'BSSID:\s*([0-9a-f:]{17})', out)
            if m:
                data["bssid"] = m.group(1)
            m = re.search(r'RSSI:\s*(-?\d+)', out)
            if m:
                data["rssi"] = int(m.group(1))
            m = re.search(r'Link speed:\s*(\d+)', out)
            if m:
                data["link_speed_mbps"] = int(m.group(1))
            m = re.search(r'Frequency:\s*(\d+)', out)
            if m:
                data["frequency"] = int(m.group(1))
            m = re.search(r'IP\s*/\s*([0-9.]+)', out)
            if m:
                data["ip"] = m.group(1)
            if data.get("ssid"):
                return data
            errors.append("cmd wifi status did not report an SSID")
    if not IS_ANDROID:
        try:
            return linux_wifi_info()
        except WifiError as exc:
            errors.append(str(exc))
    raise WifiError("; ".join(errors) or "Wi-Fi information unavailable")


def probe_gateway_near(ip, radius=8, timeout=3):
    """Find a reachable router by probing .1 of the subnet and near neighbours."""
    try:
        parts = [int(x) for x in str(ip).split(".")]
    except ValueError:
        return None
    if len(parts) != 4:
        return None
    base = ".".join(str(p) for p in parts[:3])
    # Try the conventional .1 first, then nearby hosts
    ordered = [1] + [n for n in range(2, 2 + radius)]
    for n in ordered:
        cand = "%s.%d" % (base, n)
        if cand == ip:
            continue
        code, _, _ = run(["ping", "-c", "1", "-W", "1", cand], timeout=timeout)
        if code == 0:
            return cand
    return None


def guess_gateway_from_wifi():
    """Combine everything we know to find the gateway on Android sandboxes."""
    gw = default_gateway()
    if gw:
        return gw
    ali = local_ip()
    if ali:
        gw = probe_gateway_near(ali)
        if gw:
            return gw
    try:
        data = get_wifi_info()
    except Exception:
        return None
    data_ip = _get(data, "ip", "ip_address")
    if data_ip and data_ip != ali:
        return probe_gateway_near(data_ip)
    return None


def wifi_radio_set(enable):
    """Turn Wi-Fi on/off. Returns (success, message)."""
    if have("termux-wifi-enable"):
        cmd = ["termux-wifi-enable", "true" if enable else "false"]
        code, out, errtext = run(cmd, timeout=15)
        if code == 0:
            return True, "Wi-Fi %s requested via termux-wifi-enable" % ("on" if enable else "off")
        return False, errtext or out or ("exit %d" % code)
    if IS_ANDROID and have("svc"):
        code, out, errt = run(["svc", "wifi", "enable" if enable else "disable"], timeout=10)
        if code == 0:
            return True, "Wi-Fi %s via svc (carrier privileges permitting)" % ("on" if enable else "off")
        return False, errt or "svc failed; install termux-api for reliable control"
    return False, (
        "no Wi-Fi control tool found. Install the termux-api package and the "
        "Termux:API app, then grant permissions."
    )


def freq_to_band(freq):
    try:
        f = int(freq)
    except (TypeError, ValueError):
        return "?"
    if f == 0:
        return "?"
    if f < 1000:
        f *= 1000
    if 2400 <= f <= 2500:
        return "2.4 GHz"
    if 4900 <= f <= 5925:
        return "5 GHz"
    if 5925 <= f <= 7125:
        return "6 GHz"
    if 5725 <= f < 5925:
        return "5/6 GHz"
    return "%d MHz" % f


def freq_to_channel(freq):
    try:
        f = int(freq)
    except (TypeError, ValueError):
        return "?"
    if f < 1000:
        f *= 1000
    if f == 2484:
        return "14"
    if 2412 <= f <= 2472:
        return str((f - 2407) // 5)
    if 5000 <= f <= 5900:
        return str((f - 5000) // 5)
    if 5955 <= f <= 7115:
        return str((f - 5950) // 5)
    return "?"


def estimate_distance_m(rssi, freq_mhz=None, tx_power=-40.0):
    """Log-distance path loss model, exponent 2.7 (indoor-ish)."""
    try:
        rssi = float(rssi)
    except (TypeError, ValueError):
        return None
    freq_ghz = 2.4
    try:
        f = int(freq_mhz)
        if f:
            freq_ghz = f / 1000.0 if f > 1000 else f
    except (TypeError, ValueError):
        pass
    # FSPL at 1m = 20log10(f) + 20log10(d) - 27.55 ; invert with path loss exponent
    log10_m = (tx_power - rssi - 20 * __import__("math").log10(freq_ghz) + 27.55) / 27.0
    try:
        return 10 ** log10_m
    except OverflowError:
        return None


def rssi_verdict(rssi):
    try:
        rssi = int(rssi)
    except (TypeError, ValueError):
        return "unknown", "No RSSI reported."
    if rssi >= RSSI_GOOD:
        return "excellent", "Signal is strong - full throughput expected."
    if rssi >= RSSI_FAIR:
        return "good", "Signal is fine for browsing and streaming."
    if rssi >= RSSI_WEAK:
        return "fair", "Marginal - expect slowdowns and occasional drops."
    return "poor", "Weak signal - move closer to the access point or use a repeater."


def signal_bar(rssi, width=20):
    try:
        rssi = int(rssi)
    except (TypeError, ValueError):
        return colorize("?" * width, "grey")
    # map -30 (full) .. -90 (empty)
    frac = (rssi + 90) / 60.0
    frac = max(0.0, min(1.0, frac))
    filled = int(round(frac * width))
    col = color_for_rssi(rssi)
    return colorize("\u2588" * filled, col) + colorize("\u2591" * (width - filled), "grey")


# ---------------------------------------------------------------------------
# Network primitives
# ---------------------------------------------------------------------------

def public_ip_info(timeout=10):
    """Return dict with public ip, isp, city, country etc. Uses several APIs."""
    apis = [
        ("https://ipinfo.io/json", _parse_ipinfo),
        ("https://ipapi.co/json/", _parse_ipapi),
        ("https://ifconfig.co/json", _parse_ifconfig_co),
        ("https://api.ipify.org?format=json", _parse_ipify),
    ]
    last_error = None
    for url, parser in apis:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "%s/%s" % (APP_NAME, APP_VERSION)})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
            parsed = parser(data)
            if parsed.get("ip"):
                parsed["_source"] = url
                return parsed
        except Exception as exc:
            last_error = str(exc)
            continue
    if last_error:
        raise WifiError("public IP lookup failed: %s" % last_error)
    raise WifiError("public IP lookup failed")


def _parse_ipinfo(d):
    return {
        "ip": d.get("ip"),
        "city": d.get("city"),
        "region": d.get("region"),
        "country": d.get("country"),
        "org": d.get("org"),
        "loc": d.get("loc"),
        "timezone": d.get("timezone"),
    }


def _parse_ipapi(d):
    return {
        "ip": d.get("ip"),
        "city": d.get("city"),
        "region": d.get("region"),
        "country": d.get("country_name") or d.get("country"),
        "org": d.get("org"),
        "loc": ("%s,%s" % (d.get("latitude"), d.get("longitude"))) if d.get("latitude") else None,
        "timezone": d.get("timezone"),
    }


def _parse_ifconfig_co(d):
    return {
        "ip": d.get("ip"),
        "city": d.get("city"),
        "region": d.get("region_name") or d.get("region"),
        "country": d.get("country_iso") or d.get("country"),
        "org": d.get("asn_org"),
        "loc": None,
        "timezone": d.get("time_zone"),
    }


def _parse_ipify(d):
    return {"ip": d.get("ip")}


def default_gateway():
    """Discover the default gateway IP, best-effort across platforms."""
    if have("ip"):
        code, out, _ = run(["ip", "route"], timeout=5)
        m = re.search(r"default via ([0-9.]+)", out)
        if m:
            return m.group(1)
    if have("route"):
        code, out, _ = run(["sh", "-c", "route -n 2>/dev/null || netstat -rn 2>/dev/null"], timeout=5)
        for line in out.splitlines():
            parts = line.split()
            if parts and parts[0] in ("0.0.0.0", "default") and len(parts) > 1:
                cand = parts[1] if parts[1] != "0.0.0.0" else None
                if cand:
                    return cand
    # Android fallback: p2p/rmnet gateways live in /proc/net/route
    try:
        with open("/proc/net/route", "r") as fh:
            for line in fh.readlines()[1:]:
                fields = line.split()
                if len(fields) > 2 and fields[1] == "00000000":
                    gw = struct.unpack("<L", bytes.fromhex(fields[2])[::-1])[0]
                    return socket.inet_ntoa(struct.pack("<L", gw))
    except Exception:
        pass
    return None


def local_ip():
    """Primary local IPv4 address without sending traffic."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return None
    finally:
        sock.close()


def resolve_host(host):
    try:
        return socket.gethostbyname(host)
    except socket.gaierror as exc:
        raise WifiError("cannot resolve %s: %s" % (host, exc))


def ping_stats(host, count=5, timeout=20):
    """Return dict with min/avg/max/mdev/loss using system ping."""
    if have("ping"):
        code, out, errt = run(["ping", "-c", str(count), "-W", "2", host], timeout=timeout)
        if code == 0 or out:
            loss = None
            m = re.search(r"(\d+(?:\.\d+)?)% packet loss", out)
            if m:
                loss = float(m.group(1))
            m = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)", out)
            if m:
                return {
                    "host": host,
                    "sent": count,
                    "loss_pct": loss,
                    "min_ms": float(m.group(1)),
                    "avg_ms": float(m.group(2)),
                    "max_ms": float(m.group(3)),
                    "mdev_ms": float(m.group(4)),
                    "raw": out,
                }
            if loss is not None:
                return {"host": host, "sent": count, "loss_pct": loss, "raw": out}
        if errt:
            return {"host": host, "error": errt, "raw": out}
    return {"host": host, "error": "ping unavailable or failed"}


def open_port(host, port, timeout=0.6):
    """TCP connect check. Returns bool."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, port)) == 0
    except (socket.timeout, OSError):
        return False
    finally:
        sock.close()


COMMON_PORTS = {
    21: "ftp", 22: "ssh", 23: "telnet", 25: "smtp", 53: "dns",
    80: "http", 110: "pop3", 111: "rpcbind", 135: "msrpc", 139: "netbios-ssn",
    143: "imap", 443: "https", 445: "smb", 465: "smtps", 587: "submission",
    631: "ipp", 993: "imaps", 995: "pop3s", 1433: "mssql", 1521: "oracle",
    1723: "pptp", 1883: "mqtt", 2049: "nfs", 2375: "docker", 3000: "dev-http",
    3306: "mysql", 3389: "rdp", 4444: "metasploit", 5000: "upnp/dev",
    5432: "postgres", 5900: "vnc", 6379: "redis", 8080: "http-alt",
    8443: "https-alt", 8554: "rtsp", 8888: "http-alt2", 9100: "printer",
    9200: "elasticsearch", 11211: "memcached", 27017: "mongodb",
}


def port_scan(host, ports, worker_count=64, timeout=0.6):
    """Concurrent TCP connect scan -> (open_ports, closed_count, error)."""
    ip = resolve_host(host)
    open_ports = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {pool.submit(open_port, ip, p, timeout): p for p in ports}
        for fut in concurrent.futures.as_completed(future_map):
            port = future_map[fut]
            try:
                if fut.result():
                    open_ports.append(port)
            except Exception:
                pass
    open_ports.sort()
    return open_ports, len(ports) - len(open_ports), None


def arp_table():
    """Return list of dicts {ip, mac, iface} from the ARP / neighbor table."""
    entries = []
    seen = set()
    if have("ip"):
        code, out, _ = run(["ip", "neigh"], timeout=6)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3 and re.match(r"[0-9a-fA-F:]{17}", parts[2]) and parts[2] != "00:00:00:00:00:00":
                entries.append({"ip": parts[0], "mac": fmt_mac(parts[2]), "iface": parts[-1]})
                seen.add(parts[0])
    if have("arp"):
        code, out, _ = run(["arp", "-a"], timeout=6)
        for line in out.splitlines():
            m = re.search(r"\(([0-9.]+)\) at ([0-9a-f:A-F]{17})", line)
            if not m:
                m = re.search(r"([0-9.]+) .*?([0-9a-fA-F:]{17})", line)
            if m and m.group(1) not in seen:
                entries.append({"ip": m.group(1), "mac": fmt_mac(m.group(2)), "iface": None})
                seen.add(m.group(1))
    try:
        with open("/proc/net/arp", "r") as fh:
            for line in fh.readlines()[1:]:
                fields = line.split()
                if len(fields) >= 4 and fields[3] != "00:00:00:00:00:00":
                    if fields[0] not in seen:
                        entries.append({"ip": fields[0], "mac": fields[3], "iface": fields[5] if len(fields) > 5 else None})
                        seen.add(fields[0])
    except Exception:
        pass
    return entries


OUI_CACHE = {}


def load_oui_seed():
    # Tiny embedded seed table: common vendors so lookups work offline.
    seed = {
        "b827eb": "Raspberry Pi Foundation",
        "dcA632": "Raspberry Pi Trading",
        "e45f01": "Raspberry Pi Trading",
        "001a11": "Google",
        "3c5a37": "Google",
        "f4f5e8": "Google",
        "9c7bef": "Google",
        "0018dd": "Silicondust",
        "b8ad3e": "Realme/BBK",
        "24da9b": "Motorola",
        "9c5cf9": "Samsung",
        "a0cc2b": "Samsung",
        "e4f8ef": "Samsung",
        "b0d5cc": "Samsung",
        "f0d1a9": "Apple Inc.",
        "b8e856": "Apple Inc.",
        "3c2ef9": "Apple Inc.",
        "d45763": "Apple Inc.",
        "fcfbfb": "Cisco Systems",
        "00a0c9": "Intel",
        "34e12d": "Intel",
        "a0481c": "Intel",
        "842afd": "Intel",
        "000db9": "Hewlett Packard",
        "0025b3": "Hewlett Packard",
        "d850e6": "ASUSTek",
        "2c56dc": "ASUSTek",
        "10c37b": "ASUSTek",
        "f81a67": "TP-Link",
        "1c61b4": "TP-Link",
        "50c7bf": "TP-Link",
        "60a4b7": "TP-Link",
        "48a9d2": "Xiaomi",
        "8cbebe": "Xiaomi",
        "f8a45f": "Xiaomi",
        "3c4a92": "D-Link",
        "f07d68": "D-Link",
        "001cdf": "Belkin",
        "944452": "Belkin",
        "d8d775": "Huawei",
        "00e0fc": "Huawei",
        "e0a3ac": "Huawei",
        "8c8590": "Huawei",
        "3c4797": "Amazon Technologies",
        "7c6462": "Amazon Technologies",
        "44650d": "Amazon Technologies",
        "0017fa": "Microsoft",
        "00155d": "Microsoft Corp (Hyper-V)",
        "000c29": "VMware",
        "005056": "VMware",
        "080027": "VirtualBox",
        "525400": "QEMU/KVM",
        "02005a": "QEMU (htap)",
        "b4fbe4": "Ubiquiti Networks",
        "24a43c": "Ubiquiti Networks",
        "fcecda": "Ubiquiti Networks",
        "78d294": "NETGEAR",
        "a040a0": "NETGEAR",
        "20e52a": "NETGEAR",
        "c46e1f": "TP-Link (deco)",
        "706d15": "Cisco-Linksys",
        "00246b": "Motorola",
        "001bd4": "Motorola",
        "a4c138": "Motorola",
        "5c5188": "Motorola",
        "4849c7": "Samsung",
        "78321b": "Samsung",
        "1c5a3e": "Samsung",
        "6c2f2c": "Samsung",
        "c819f7": "Samsung",
        "d0c24e": "Samsung",
        "ac5a14": "Samsung",
        "d022be": "Samsung",
        "12b5e7": "Private/Locally-assigned",
        "56a845": "Private/Locally-assigned",
        "a25d5c": "Private/Locally-assigned",
    }
    for k, v in seed.items():
        OUI_CACHE[k.lower()] = v


def lookup_mac_vendor(mac):
    """Look up vendor via embedded seed, then (optionally) macvendors.com."""
    if not OUI_CACHE:
        load_oui_seed()
    mac = re.sub(r"[^0-9a-fA-F]", "", str(mac)).lower()
    if len(mac) < 6:
        return "invalid MAC"
    oui = mac[:6]
    if oui in OUI_CACHE:
        return OUI_CACHE[oui]
    # Second octet bit 0x02 => locally administered (randomised)
    try:
        if int(mac[2:4], 16) & 0x02:
            OUI_CACHE[oui] = "Locally administered / randomised MAC"
            return OUI_CACHE[oui]
    except ValueError:
        pass
    try:
        req = urllib.request.Request(
            "https://api.macvendors.com/%s" % mac[:6],
            headers={"User-Agent": "%s/%s" % (APP_NAME, APP_VERSION)},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            vendor = resp.read().decode("utf-8", "replace").strip()
        if vendor and "errors" not in vendor.lower():
            OUI_CACHE[oui] = vendor
            return vendor
    except Exception:
        pass
    return "Unknown vendor (%s)" % oui.upper()


# ---------------------------------------------------------------------------
# Command: wifi info
# ---------------------------------------------------------------------------

def _get(data, *keys, default=None):
    for k in keys:
        if k in data and data[k] not in (None, ""):
            return data[k]
    return default


def cmd_wifi_info(args=None):
    print(title("Wi-Fi Connection Details"))
    try:
        data = get_wifi_info()
    except WifiError as exc:
        print(err("Could not read Wi-Fi state: %s" % exc))
        if IS_TERMUX and not _termux_wifi_available():
            print(info("Install the helper:  pkg install termux-api  (plus the Termux:API app)"))
        return 1
    print()
    ssid = _get(data, "ssid", "SSID", default="(hidden / unknown)")
    bssid = _get(data, "bssid", "BSSID", default="-")
    rssi = _get(data, "rssi", "RSSI", default=None)
    freq = _get(data, "frequency", "freq", "frequency_mhz", default=None)
    speed = _get(data, "link_speed_mbps", "link_speed", "tx_link_speed", default=None)
    ip = _get(data, "ip", "ip_address", default=None)
    if isinstance(ssid, str):
        ssid_clean = ssid.strip('"')
    else:
        ssid_clean = str(ssid)

    print(kv("SSID", colorize(ssid_clean, "bcyan", bold=True)))
    if ssid_clean.startswith("<") and ssid_clean.endswith(">"):
        print(info("SSID is hidden by Android for non-system callers; enable Location permission."))
    if bssid and bssid != "-":
        print(kv("BSSID", fmt_mac(bssid)))
        vendor = lookup_mac_vendor(bssid)
        print(kv("AP vendor", vendor))
    if freq:
        band = freq_to_band(freq)
        ch = freq_to_channel(freq)
        print(kv("Frequency", "%s MHz  (%s, channel %s)" % (freq, band, ch)))
    if rssi not in (None, "", "?"):
        verdict, advice = rssi_verdict(rssi)
        col = color_for_rssi(rssi)
        print(kv("Signal (RSSI)", colorize("%s dBm  [%s]" % (rssi, verdict), col, bold=True)))
        print(kv("Signal bar", signal_bar(rssi)))
        est = estimate_distance_m(rssi, freq)
        if est is not None:
            print(kv("Est. distance", "%.1f m (rough)" % est))
        print(info(advice))
    if speed not in (None, "", 0):
        print(kv("Link speed", "%s Mbps" % speed))
        if freq:
            band = freq_to_band(freq)
            if band == "2.4 GHz" and int(float(speed)) < 100:
                print(warn("You are on 2.4 GHz - switching to the 5 GHz SSID will usually be faster."))
            elif band == "5 GHz" and int(float(speed)) < 200:
                print(info("5 GHz link is below 200 Mbps - check AP distance / channel congestion."))
    if ip:
        print(kv("Device IPv4", ip))
    gw = guess_gateway_from_wifi()
    if gw:
        print(kv("Gateway", gw))
    print(kv("Supplicant", _get(data, "supplicant_state", default="n/a")))
    print(kv("Source", data.get("_source") or data.get("source") or ("termux-api" if _termux_wifi_available() else "system")))
    extra = {k: v for k, v in data.items() if k not in {
        "ssid", "bssid", "rssi", "frequency", "link_speed_mbps", "supplicant_state",
        "ip", "_source", "source",
    }}
    if extra:
        print()
        print(section("Additional fields"))
        for k in sorted(extra):
            print(kv(k, extra[k]))
    print()
    print(rule())
    print(bullet("tip: `ipds quality` gives advice, `ipds monitor` tracks it live."))
    return 0


# ---------------------------------------------------------------------------
# Command: wifi scan
# ---------------------------------------------------------------------------

def cmd_wifi_scan(args=None):
    print(title("Nearby Wi-Fi Networks"))
    print(info("Scanning (up to ~30s; grant Location permission to Termux:API if it fails)"))
    try:
        networks = termux_scan_info()
    except WifiError as exc:
        print(err("Scan failed: %s" % exc))
        if not _termux_wifi_available():
            print(info("Install: pkg install termux-api, then install the Termux:API app."))
        return 1
    if not networks:
        print(warn("No networks returned."))
        return 1

    rows = []
    for n in networks:
        ssid = n.get("SSID") or n.get("ssid") or ""
        if ssid.startswith("<") or ssid == "":
            ssid = "(hidden)"
        bssid = n.get("BSSID") or n.get("bssid") or ""
        rssi = n.get("RSSI", n.get("rssi"))
        freq = n.get("frequency", n.get("freq", n.get("frequency_mhz")))
        cap = n.get("capabilities", n.get("capability", "")) or ""
        rows.append({
            "ssid": ssid,
            "bssid": fmt_mac(bssid) if bssid else "",
            "rssi": rssi,
            "freq": freq,
            "band": freq_to_band(freq) if freq else "?",
            "ch": freq_to_channel(freq) if freq else "?",
            "cap": cap,
            "bw": str(n.get("channel_bandwidth_mhz") or ""),
        })
    open_nets = [r for r in rows if "WPA" not in r["cap"].upper() and "WEP" not in r["cap"].upper() and r["cap"]]
    wpa3 = [r for r in rows if "SAE" in r["cap"].upper()] or [r for r in rows if "RSN" in r["cap"].upper() and "WPA3" in r["cap"].upper()]
    r24 = [r for r in rows if r["band"] == "2.4 GHz"]
    r5 = [r for r in rows if r["band"] == "5 GHz"]
    r6 = [r for r in rows if r["band"] == "6 GHz"]
    print()
    print(kv("Networks visible", len(rows)))
    print(kv("Band split", "2.4GHz=%d  5GHz=%d  6GHz=%d" % (len(r24), len(r5), len(r6))))
    print(kv("Security", "WPA3/SAE=%d  Open=%d" % (len(wpa3), len(open_nets))))
    print()
    rows.sort(key=lambda r: (-int(r["rssi"]) if isinstance(r["rssi"], int) else 999))

    # Column widths adapt to terminal
    tw = max(40, min(terminal_width(), 100))
    show_mac = tw >= 80
    name_w = 22
    print(colorize(pad("#", 3) + pad("SSID", name_w) + (pad("BSSID", 19) if show_mac else "") +
                   pad("SIGNAL", 9) + pad("BAND", 9) + pad("CH", 4) + pad("BW", 7) + "SECURITY", "bold"))
    print(rule("\u2500"))
    for idx, r in enumerate(rows, 1):
        rssi = r["rssi"]
        col = color_for_rssi(rssi)
        cap = r["cap"].upper()
        if "SAE" in cap or "WPA3" in cap:
            sec = colorize("WPA3", "green")
        elif "RSN" in cap or "WPA2" in cap:
            sec = colorize("WPA2", "cyan")
        elif "WPA" in cap:
            sec = colorize("WPA", "yellow")
        elif "WEP" in cap:
            sec = colorize("WEP", "bred")
        elif cap:
            sec = colorize("OPEN", "bred", bold=True)
        else:
            sec = colorize("?", "grey")
        line = pad(str(idx), 3)
        ssid_disp = r["ssid"]
        if visible_len(ssid_disp) > name_w - 1:
            ssid_disp = ssid_disp[: name_w - 2] + "\u2026"
        line += pad(ssid_disp, name_w)
        if show_mac:
            line += pad(r["bssid"], 19)
        line += pad(colorize("%s" % (rssi if rssi is not None else "?"), col), 9)
        line += pad(r["band"], 9)
        line += pad(r["ch"], 4)
        if r.get("bw"):
            line += pad(colorize(r["bw"] + "MHz", "grey"), 7)
        line += sec
        print(line)
    if open_nets:
        print()
        print(warn("%d open (unencrypted) network(s) visible - avoid them for anything sensitive." % len(open_nets)))
    if r5 and len(r24) > len(r5):
        print(info("More 2.4 GHz than 5 GHz networks - 2.4 GHz is likely crowded near you."))
    return 0


# ---------------------------------------------------------------------------
# Command: wifi on/off
# ---------------------------------------------------------------------------

def cmd_wifi_off(args=None):
    print(title("Turn Wi-Fi Off"))
    if not confirm("Really disable Wi-Fi now?", default=False):
        print(info("Cancelled."))
        return 0
    success, msg = wifi_radio_set(False)
    print(ok(msg) if success else err(msg))
    return 0 if success else 1


def cmd_wifi_on(args=None):
    print(title("Turn Wi-Fi On"))
    success, msg = wifi_radio_set(True)
    print(ok(msg) if success else err(msg))
    return 0 if success else 1


# ---------------------------------------------------------------------------
# Command: quality
# ---------------------------------------------------------------------------

def cmd_quality(args=None):
    print(title("Signal Quality + Advice"))
    try:
        data = get_wifi_info()
    except WifiError as exc:
        print(err(str(exc)))
        return 1
    rssi = _get(data, "rssi", "RSSI")
    freq = _get(data, "frequency", "freq", "frequency_mhz")
    speed = _get(data, "link_speed_mbps", "link_speed")
    print()
    if rssi is None:
        print(warn("No RSSI available from this platform."))
        return 1
    verdict, advice = rssi_verdict(rssi)
    col = color_for_rssi(rssi)
    print(kv("RSSI", colorize("%s dBm" % rssi, col, bold=True)))
    print(kv("Verdict", colorize(verdict.upper(), col, bold=True)))
    print(kv("Meter", signal_bar(rssi, 30) + " %d%%" % int((int(rssi) + 90) / 60 * 100)))
    if freq:
        print(kv("Band", freq_to_band(freq)))
    if speed:
        print(kv("Link speed", "%s Mbps" % speed))
    print()
    print(section("Advice"))
    print(info(advice))
    recommendations = []
    if int(rssi) < RSSI_FAIR:
        recommendations.append("Move closer to the router / remove metal or concrete obstructions.")
    if int(rssi) < RSSI_WEAK:
        recommendations.append("Consider a Wi-Fi extender or mesh node near this spot.")
    if freq and freq_to_band(freq) == "2.4 GHz":
        recommendations.append("If your router broadcasts a 5 GHz SSID, join it for higher throughput.")
    if freq and freq_to_band(freq) == "5 GHz" and int(rssi) < RSSI_FAIR:
        recommendations.append("5 GHz has shorter range - 2.4 GHz may be more stable here.")
    if speed and int(float(speed)) < 50 and int(rssi) >= RSSI_FAIR:
        recommendations.append("Signal is fine but link speed is low - check for channel congestion.")
    if not recommendations:
        recommendations.append("Nothing to fix - your link looks healthy.")
    for rec in recommendations:
        print(bullet(rec, color_for_rssi(rssi)))
    print()
    print(section("Latency check"))
    gw = guess_gateway_from_wifi()
    if gw:
        stats = ping_stats(gw, count=3, timeout=12)
        if "avg_ms" in stats:
            print(kv("Gateway ping", "%.1f ms avg over %d packets" % (stats["avg_ms"], stats["sent"])))
        elif "loss_pct" in stats:
            print(kv("Gateway ping", "100%% loss - gateway may block ICMP"))
    stats = ping_stats("1.1.1.1", count=3, timeout=12)
    if "avg_ms" in stats:
        print(kv("Internet ping", "%.1f ms avg" % stats["avg_ms"]))
        if stats["avg_ms"] > 200:
            print(warn("Internet latency is high (>200ms) - may indicate congestion."))
    return 0


# ---------------------------------------------------------------------------
# Command: signal monitor
# ---------------------------------------------------------------------------

def cmd_monitor(args=None):
    seconds = getattr(args, "seconds", 60) or 60
    interval = getattr(args, "interval", 3) or 3
    threshold = getattr(args, "threshold", RSSI_WEAK)
    print(title("Signal Monitor"))
    print(kv("Duration", "%ds (interval %ds)" % (seconds, interval)))
    print(kv("Alert below", "%s dBm" % threshold))
    print(info("Press Ctrl-C to stop early."))
    print()
    samples = []
    start = time.time()
    last_alert = 0
    try:
        while time.time() - start < seconds:
            try:
                data = get_wifi_info()
                rssi = _get(data, "rssi", "RSSI")
                ssid = _get(data, "ssid", default="?")
                bssid = _get(data, "bssid", default="")
            except WifiError as exc:
                print(err(str(exc)))
                return 1
            if rssi is None:
                print(warn("No RSSI available."))
                return 1
            samples.append((time.time(), int(rssi)))
            col = color_for_rssi(rssi)
            elapsed = int(time.time() - start)
            line = "%s  %s  %s %s dBm  %s" % (
                colorize("%04ds" % elapsed, "grey"),
                pad(str(ssid)[:18], 18),
                signal_bar(rssi, 16),
                colorize(str(rssi), col, bold=True),
                colorize("%s %s" % (freq_to_band(_get(data, "frequency", "frequency_mhz")), fmt_mac(bssid)), "grey"),
            )
            print(line)
            if int(rssi) < int(threshold) and (time.time() - last_alert) > 20:
                last_alert = time.time()
                notify_user("Weak Wi-Fi", "Signal dropped to %s dBm on %s" % (rssi, ssid))
                print(warn("Alert: signal below threshold (%s dBm < %s dBm)" % (rssi, threshold)))
            time.sleep(interval)
    except KeyboardInterrupt:
        print()
        print(info("Monitor stopped by user."))
    print()
    print(section("Summary"))
    if not samples:
        print(info("No samples collected."))
        return 0
    values = [v for _, v in samples]
    avg = sum(values) / float(len(values))
    print(kv("Samples", len(values)))
    print(kv("Min / Max", "%d / %d dBm" % (min(values), max(values))))
    print(kv("Average", colorize("%.1f dBm" % avg, color_for_rssi(avg))))
    drops = sum(1 for a, b in zip(values, values[1:]) if b - a <= -8)
    print(kv("Sudden drops", drops))
    if drops:
        print(warn("Signal drops sharply - possible interference or roaming between APs."))
    return 0


def notify_user(title_text, body):
    """Best-effort notification: termux-notification, then toast, then nothing."""
    if have("termux-notification"):
        run(["termux-notification", "--title", title_text, "--content", body], timeout=8)
    elif have("termux-toast"):
        run(["termux-toast", "-g", "top", "%s: %s" % (title_text, body)], timeout=8)


# ---------------------------------------------------------------------------
# Command: public IP
# ---------------------------------------------------------------------------

def cmd_ip(args=None):
    print(title("Public IP + Geolocation"))
    print(info("Querying..."))
    try:
        data = public_ip_info()
    except WifiError as exc:
        print(err(str(exc)))
        return 1
    print()
    print(kv("Public IP", colorize(data.get("ip"), "bcyan", bold=True)))
    print(kv("City", data.get("city") or "-"))
    print(kv("Region", data.get("region") or "-"))
    print(kv("Country", data.get("country") or "-"))
    print(kv("ISP / Org", data.get("org") or "-"))
    if data.get("loc"):
        print(kv("Coordinates", data["loc"]))
        print(info("https://www.openstreetmap.org/?mlat=%s" % data["loc"].replace(",", "&mlon=")))
    print(kv("Timezone", data.get("timezone") or "-"))
    li = local_ip()
    if li:
        print(kv("Local IPv4", li))
        when = "private (NAT)" if is_private_ip(li) else "public (directly routable)"
        print(kv("Local IP class", when))
    if data.get("ip") and li and data.get("ip") == li:
        print(info("Public IP equals local IP - you are directly exposed to the internet (no NAT)."))
    print(kv("Source", data.get("_source", "-")))
    return 0


# ---------------------------------------------------------------------------
# Command: DNS
# ---------------------------------------------------------------------------

DNS_RESOLVERS = {
    "system": None,
    "Cloudflare 1.1.1.1": "1.1.1.1",
    "Google 8.8.8.8": "8.8.8.8",
    "Quad9 9.9.9.9": "9.9.9.9",
    "OpenDNS 208.67.222.222": "208.67.222.222",
    "AdGuard 94.140.14.14": "94.140.14.14",
}


def cmd_dns(args=None):
    domain = getattr(args, "domain", None) or "example.com"
    print(title("DNS Resolution Test"))
    print(kv("Domain", domain))
    print()
    print(colorize(pad("RESOLVER", 26) + pad("IP", 18) + pad("RESULT", 18) + "TIME", "bold"))
    print(rule("\u2500"))
    system_result = None
    for label, server in DNS_RESOLVERS.items():
        t0 = time.time()
        if server is None:
            try:
                infos = socket.getaddrinfo(domain, 80, socket.AF_INET)
                ips = sorted({i[4][0] for i in infos})
                result = ", ".join(ips) if ips else "-"
                system_result = result
            except socket.gaierror as exc:
                result = "FAIL (%s)" % exc.args[-1] if exc.args else "FAIL"
        else:
            result = dns_query_a(domain, server)
        elapsed = (time.time() - t0) * 1000.0
        if result.startswith("FAIL"):
            res_cell = colorize("FAIL", "red")
            time_cell = colorize("%.0f ms" % elapsed, "grey")
        else:
            res_cell = colorize(result, "green")
            time_cell = colorize("%.0f ms" % elapsed, color_for_latency(elapsed))
        print(pad(label, 26) + pad(server or "system resolver", 18) + pad(res_cell, 18) + time_cell)
    print()
    if have("dig") and system_result:
        code, out, _ = run(["dig", "+short", domain, "A"], timeout=8)
        if code == 0 and out:
            print(section("dig A record"))
            print(out)
        code, out, _ = run(["dig", "+short", domain, "MX"], timeout=8)
        if code == 0 and out:
            print(section("dig MX record"))
            print(out)
    return 0


def color_for_latency(ms):
    if ms < 30:
        return "green"
    if ms < 100:
        return "cyan"
    if ms < 300:
        return "yellow"
    return "red"


def dns_query_a(domain, server, timeout=3.0):
    """Minimal DNS A-record query over UDP, pure stdlib."""
    try:
        txn = struct.pack(">H", int(time.time()) & 0xFFFF)
        flags = struct.pack(">H", 0x0100)  # standard query, recursion desired
        header = txn + flags + struct.pack(">HHHH", 1, 0, 0, 0)
        qname = b""
        for part in domain.rstrip(".").split("."):
            qname += struct.pack(">B", len(part)) + part.encode("idna")
        qname += b"\x00"
        packet = header + qname + struct.pack(">HH", 1, 1)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        sock.sendto(packet, (server, 53))
        data, _ = sock.recvfrom(2048)
        sock.close()
        ancount = struct.unpack(">H", data[6:8])[0]
        if ancount == 0:
            return "FAIL (no answer)"
        # Walk past header, then question
        idx = 12
        while idx < len(data) and data[idx] != 0:
            idx += data[idx] + 1
        idx += 1 + 4
        ips = []
        for _ in range(ancount):
            if idx >= len(data):
                break
            if data[idx] & 0xC0 == 0xC0:
                idx += 2
            else:
                while idx < len(data) and data[idx] != 0:
                    idx += data[idx] + 1
                idx += 1
            rtype, rclass, ttl, rdlen = struct.unpack(">HHIH", data[idx:idx + 10])
            idx += 10
            rdata = data[idx:idx + rdlen]
            idx += rdlen
            if rtype == 1 and rdlen == 4:
                ips.append(socket.inet_ntoa(rdata))
        return ", ".join(ips) if ips else "FAIL (no A)"
    except socket.timeout:
        return "FAIL (timeout)"
    except Exception as exc:
        return "FAIL (%s)" % str(exc)[:20]


# ---------------------------------------------------------------------------
# Command: latency
# ---------------------------------------------------------------------------

def cmd_latency(args=None):
    hosts = []
    if getattr(args, "host", None):
        hosts = [args.host]
    else:
        gw = guess_gateway_from_wifi()
        if gw:
            hosts.append(gw)
        hosts += ["1.1.1.1", "8.8.8.8", "google.com"]
    print(title("Latency / Ping"))
    print()
    print(colorize(pad("HOST", 22) + pad("AVG", 10) + pad("MIN", 10) + pad("MAX", 10) + "LOSS", "bold"))
    print(rule("\u2500"))
    for h in hosts:
        stats = ping_stats(h, count=5, timeout=20)
        if "avg_ms" in stats:
            print(pad(h, 22) +
                  pad(colorize("%.1f ms" % stats["avg_ms"], color_for_latency(stats["avg_ms"])), 10) +
                  pad("%.1f ms" % stats["min_ms"], 10) +
                  pad("%.1f ms" % stats["max_ms"], 10) +
                  ("%.0f%%" % (stats.get("loss_pct") or 0)))
        else:
            print(pad(h, 22) + colorize("unreachable", "red") + "  " + str(stats.get("error", ""))[:40])
    print()
    print(bullet("<30ms excellent, <100ms good, <200ms playable, >200ms problematic", "grey"))
    return 0


# ---------------------------------------------------------------------------
# Command: traceroute
# ---------------------------------------------------------------------------

def cmd_trace(args=None):
    host = getattr(args, "host", None) or "1.1.1.1"
    max_hops = getattr(args, "hops", None) or 20
    print(title("Traceroute: %s" % host))
    if have("traceroute"):
        code, out, errt = run(["traceroute", "-w", "2", "-m", str(max_hops), host], timeout=90)
        if out:
            print(out)
            return 0
        print(err(errt or "traceroute produced no output"))
        return 1
    if have("tracepath"):
        code, out, errt = run(["tracepath", "-m", str(max_hops), host], timeout=120)
        if out:
            print(out)
            return 0
        print(err(errt or "tracepath produced no output"))
        return 1
    # Pure-Python fallback: ICMP via ping TTL sweep
    print(info("traceroute/tracepath not installed - using TTL sweep with ping."))
    print(info("Install for better results:  pkg install traceroute"))
    findings = python_traceroute(host, max_hops)
    if not findings:
        print(err("TTL sweep yielded nothing (ICMP may be filtered)."))
        return 1
    for ttl, ip, ms in findings:
        print(pad(str(ttl), 3) + pad(ip or "*", 18) + (("%.1f ms" % ms) if ms is not None else ""))
    return 0


def python_traceroute(host, max_hops=20):
    ip = resolve_host(host)
    results = []
    for ttl in range(1, max_hops + 1):
        t0 = time.time()
        code, out, _ = run(["ping", "-c", "1", "-W", "1", "-t", str(ttl), ip], timeout=6)
        elapsed = (time.time() - t0) * 1000
        m = re.search(r"From ([0-9.]+)", out)
        if m:
            results.append((ttl, m.group(1), elapsed))
            if m.group(1) == ip:
                break
            continue
        m = re.search(r"(\d+) bytes from ([0-9.]+)", out)
        if m:
            results.append((ttl, m.group(2), elapsed))
            if m.group(2) == ip:
                break
            continue
        results.append((ttl, None, None))
        if code == 124:
            break
    return results


# ---------------------------------------------------------------------------
# Command: port scan
# ---------------------------------------------------------------------------

def parse_port_spec(spec):
    ports = set()
    for chunk in str(spec).split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            a, b = chunk.split("-", 1)
            a, b = int(a), int(b)
            if a > b:
                a, b = b, a
            ports.update(range(max(1, a), min(65535, b) + 1))
        else:
            ports.add(int(chunk))
    return sorted(p for p in ports if 1 <= p <= 65535)


def cmd_ports(args=None):
    host = getattr(args, "host", None) or guess_gateway_from_wifi() or "127.0.0.1"
    spec = getattr(args, "range", None)
    print(title("TCP Port Scan"))
    try:
        ip = resolve_host(host)
    except WifiError as exc:
        print(err(str(exc)))
        return 1
    print(kv("Target", "%s (%s)" % (host, ip)) if host != ip else kv("Target", ip))
    if spec:
        try:
            ports = parse_port_spec(spec)
        except ValueError:
            print(err("Invalid --range, expected e.g. 1-1024 or 22,80,443"))
            return 1
    else:
        ports = sorted(COMMON_PORTS)
    print(kv("Ports", "%d ports (%s)" % (len(ports), "custom range" if spec else "common list")))
    print(kv("Mode", "TCP connect"))
    if len(ports) > 2000:
        print(warn("Large scan - this may take a while. Be considerate; only scan hosts you own."))
    print()
    print(info("Scanning..."))
    t0 = time.time()
    open_ports, closed, _ = port_scan(host, ports)
    elapsed = time.time() - t0
    print(kv("Elapsed", "%.1fs" % elapsed))
    print()
    if open_ports:
        print(section("Open ports"))
        print(colorize(pad("PORT", 8) + pad("SERVICE", 16) + "NOTE", "bold"))
        print(rule("\u2500"))
        for p in open_ports:
            svc = COMMON_PORTS.get(p, "unknown")
            note = ""
            if svc in ("telnet", "ftp"):
                note = colorize("insecure, cleartext protocol", "yellow")
            elif svc in ("rdp", "vnc"):
                note = colorize("remote desktop exposed - secure it", "yellow")
            elif svc in ("redis", "mongodb", "elasticsearch", "memcached"):
                note = colorize("database - should not be internet-facing", "red")
            elif svc in ("http", "https"):
                note = colorize("web service", "grey")
            print(pad(str(p), 8) + pad(svc, 16) + note)
    else:
        print(info("No open ports found in the tested set."))
    print()
    print(kv("Closed/filtered", closed))
    print(bullet("Only scan hosts and networks you own or have permission to test.", "grey"))
    return 0


# ---------------------------------------------------------------------------
# Command: LAN discovery
# ---------------------------------------------------------------------------

def cmd_lan(args=None):
    print(title("LAN Discovery"))
    gw = guess_gateway_from_wifi()
    li = local_ip()
    print(kv("This device", li or "-"))
    print(kv("Gateway", gw or "-"))
    substr = None
    if li and li.count(".") == 3 and is_private_ip(li):
        substr = ".".join(li.split(".")[:3]) + "."
    print(kv("Local subnet", (substr + "0/24") if substr else "-"))
    print()
    print(section("ARP / neighbour cache"))
    entries = arp_table()
    self_mac = None
    if entries:
        print(colorize(pad("IP", 17) + pad("MAC", 20) + "VENDOR", "bold"))
        print(rule("\u2500"))
        for e in sorted(entries, key=lambda x: ipaddress.IPv4Address(x["ip"]) if re.match(r"^[0-9.]+$", x["ip"]) else ipaddress.IPv4Address("255.255.255.255")):
            vendor = lookup_mac_vendor(e["mac"])
            tag = ""
            if e["ip"] == gw:
                tag = colorize(" [gateway/router]", "bcyan", bold=True)
            print(pad(e["ip"], 17) + pad(e["mac"], 20) + vendor + tag)
    else:
        print(info("ARP table is empty (normal on Android below the shell sandbox)."))
    print()
    print(section("Ping sweep"))
    hosts = []
    if substr:
        print(info("Pinging 254 addresses in %s0/24 (about 10-30s)..." % substr))
        def pingable(n):
            ip = substr + str(n)
            code, out, _ = run(["ping", "-c", "1", "-W", "1", ip], timeout=4)
            return ip if code == 0 else None
        with concurrent.futures.ThreadPoolExecutor(max_workers=48) as pool:
            for res in pool.map(pingable, range(1, 255)):
                if res:
                    hosts.append(res)
        if hosts:
            known = {e["ip"]: e["mac"] for e in entries}
            for h in sorted(hosts, key=lambda x: ipaddress.IPv4Address(x)):
                mac = known.get(h, "")
                vendor = lookup_mac_vendor(mac) if mac else ""
                tag = " [gateway]" if h == gw else (" [you]" if h == li else "")
                print(pad(h, 17) + pad(mac or "-", 20) + vendor + colorize(tag, "bcyan"))
        else:
            print(info("No hosts answered ICMP (many mobiles filter it)."))
    else:
        print(info("Skipped - no private IPv4 subnet detected."))
    print()
    print(kv("Total discovered", len(set(hosts) | {e["ip"] for e in entries})))
    print(bullet("Some IoT devices block ping - check your router's client list for the rest.", "grey"))
    return 0


# ---------------------------------------------------------------------------
# Command: subnet calculator
# ---------------------------------------------------------------------------

def cmd_subnet(args=None):
    cidr = getattr(args, "cidr", None)
    print(title("Subnet Calculator"))
    if not cidr:
        li = local_ip() or "192.168.1.1"
        guess = ".".join(li.split(".")[:3]) + ".0/24"
        try:
            cidr = input("Enter network in CIDR form [%s]: " % guess).strip() or guess
        except (EOFError, KeyboardInterrupt):
            print()
            cidr = guess
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError as exc:
        print(err("Invalid CIDR %r: %s" % (cidr, exc)))
        return 1
    hosts = list(net.hosts()) if net.num_addresses > 2 else []
    print()
    print(kv("Network", str(net.network_address)))
    print(kv("CIDR", "%s/%d" % (net.network_address, net.prefixlen)))
    print(kv("Netmask", str(net.netmask)))
    print(kv("Wildcard", str(net.hostmask)))
    print(kv("Broadcast", str(net.broadcast_address) if net.version == 4 else "n/a"))
    print(kv("Usable hosts", net.num_addresses - 2 if net.num_addresses > 2 else 0))
    print(kv("Total addresses", net.num_addresses))
    print(kv("Class", classify_network(net)))
    print(kv("Private (RFC1918)", "yes" if net.is_private else "no"))
    if net.version == 4:
        if hosts:
            print(kv("First host", str(hosts[0])))
            print(kv("Last host", str(hosts[-1])))
        if net.num_addresses <= 256:
            print()
            print(section("Host list"))
            for h in hosts:
                print("  " + str(h))
        else:
            print()
            print(info("Large subnet - host list suppressed (first 8 shown):"))
            for h in hosts[:8]:
                print("  " + str(h))
    return 0


def classify_network(net):
    first = int(net.network_address)
    if net.version == 4:
        if 1 <= first <= 126:
            return "Class A (1.0.0.0 - 126.255.255.255)"
        if 128 <= first < 192:
            return "Class B (128.0.0.0 - 191.x.x.x)"
        if 192 <= first < 224:
            return "Class C (192.0.0.0 - 223.x.x.x)"
        if 224 <= first < 240:
            return "Class D (multicast)"
        return "Class E (reserved)"
    return "IPv6"


# ---------------------------------------------------------------------------
# Command: MAC vendor lookup
# ---------------------------------------------------------------------------

def cmd_mac(args=None):
    mac = getattr(args, "mac", None)
    print(title("MAC Vendor Lookup"))
    if not mac:
        entries = arp_table()
        if entries:
            print(section("From your ARP table"))
            print(colorize(pad("MAC", 20) + "VENDOR", "bold"))
            print(rule("\u2500"))
            for e in entries:
                print(pad(e["mac"], 20) + lookup_mac_vendor(e["mac"]))
            print()
        try:
            mac = input("Enter MAC (or blank to skip): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            mac = ""
        if not mac:
            return 0
    cleaned = re.sub(r"[^0-9a-fA-F]", "", mac)
    if len(cleaned) != 12:
        print(err("That does not look like a MAC address: %r" % mac))
        return 1
    print()
    print(kv("MAC", fmt_mac(cleaned)))
    print(kv("OUI", cleaned[:6].upper()))
    print(kv("Vendor", colorize(lookup_mac_vendor(cleaned), "bcyan", bold=True)))
    token = int(cleaned[2:4], 16)
    mac_type = "Unicast" if not (token & 0x01) else "Multicast"
    scope = "Globally administered (real vendor)" if not (token & 0x02) else "Locally administered (random/private)"
    print(kv("Address type", "%s, %s" % (mac_type, scope)))
    return 0


# ---------------------------------------------------------------------------
# Command: HTTP headers
# ---------------------------------------------------------------------------

def wrap_value(value, width, limit=3):
    """Wrap a long header value into indented chunks (max `limit` lines)."""
    value = str(value)
    width = max(20, width)
    if len(value) <= width:
        return [value]
    chunks = [value[i:i + width] for i in range(0, len(value), width)]
    if len(chunks) > limit:
        chunks = chunks[:limit]
        chunks[-1] = chunks[-1][: max(0, width - 12)] + " \u2026(+%d chars)" % (len(value) - width * limit)
    return chunks


SECURITY_HEADERS = {
    "strict-transport-security": "HSTS - forces HTTPS",
    "content-security-policy": "CSP - blocks injected scripts",
    "x-frame-options": "blocks clickjacking",
    "x-content-type-options": "stops MIME sniffing",
    "referrer-policy": "limits referrer leakage",
    "permissions-policy": "restricts browser features",
}


def cmd_headers(args=None):
    url = getattr(args, "url", None) or "https://example.com"
    if "://" not in url:
        url = "https://" + url
    print(title("HTTP Header Check"))
    print(kv("URL", url))
    print()
    req = urllib.request.Request(url, method="GET", headers={
        "User-Agent": "%s/%s" % (APP_NAME, APP_VERSION),
        "Accept": "text/html,application/xhtml+xml",
    })
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            headers = resp.headers
            body_peek = resp.read(2048)
    except urllib.error.HTTPError as exc:
        status = exc.code
        headers = exc.headers
        body_peek = b""
    except Exception as exc:
        print(err("Request failed: %s" % exc))
        return 1
    elapsed = (time.time() - t0) * 1000
    col = "green" if 200 <= status < 400 else ("yellow" if status < 500 else "red")
    print(kv("Status", colorize("%d" % status, col, bold=True)))
    print(kv("Latency", colorize("%.0f ms" % elapsed, color_for_latency(elapsed))))
    server = headers.get("Server") or "-"
    print(kv("Server", server))
    print(kv("Content-Type", headers.get("Content-Type") or "-"))
    print(kv("Content-Length", headers.get("Content-Length") or "-"))
    print()
    print(section("All response headers"))
    width = max(40, terminal_width())
    for k in sorted(headers.keys(), key=lambda s: s.lower()):
        value = str(headers.get(k))
        if k.lower() == "set-cookie":
            value = "<cookie value hidden>"
        lines = wrap_value(value, width - 30)
        print("  " + colorize(pad(k, 28), "grey") + lines[0])
        for extra in lines[1:]:
            print("  " + " " * 28 + colorize(extra, "grey"))
    print()
    print(section("Security headers"))
    present = 0
    for name, desc in SECURITY_HEADERS.items():
        val = headers.get(name)
        if val:
            present += 1
            print(ok("%s - %s" % (name, desc)))
        else:
            print(warn("missing %s (%s)" % (name, desc)))
    score = int(present / float(len(SECURITY_HEADERS)) * 100)
    print()
    print(kv("Security score", colorize("%d%%" % score, color_for_latency(100 - score))))
    return 0


# ---------------------------------------------------------------------------
# Command: report
# ---------------------------------------------------------------------------

def collect_report(args=None):
    report = {
        "generated_at": now_str(),
        "app": {"name": APP_NAME, "version": APP_VERSION},
        "system": {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "android": IS_ANDROID,
            "termux": IS_TERMUX,
            "hostname": socket.gethostname(),
            "local_ip": local_ip(),
            "gateway": guess_gateway_from_wifi(),
        },
    }
    try:
        report["wifi"] = get_wifi_info()
    except WifiError as exc:
        report["wifi"] = {"error": str(exc)}
    try:
        report["public_ip"] = public_ip_info()
    except WifiError as exc:
        report["public_ip"] = {"error": str(exc)}
    stats = ping_stats("1.1.1.1", count=3, timeout=15)
    stats.pop("raw", None)
    report["ping_1_1_1_1"] = stats
    gw = report["system"].get("gateway")
    if gw:
        gw_stats = ping_stats(gw, count=3, timeout=15)
        gw_stats.pop("raw", None)
        report["ping_gateway"] = gw_stats
    report["arp_count"] = len(arp_table())
    details = report.get("wifi") or {}
    if "rssi" in details:
        verdict, advice = rssi_verdict(details["rssi"])
        report["signal_verdict"] = {"verdict": verdict, "advice": advice}
    report["tools"] = {t[0]: have(t[0]) for t in TOOL_LIST}
    return report


def cmd_report(args=None):
    print(title("Diagnostic Report"))
    print(info("Collecting data..."))
    report = collect_report()
    print(json.dumps(report, indent=2, default=str))
    out = getattr(args, "out", None)
    if out is None:
        out = auto_report_path()
    try:
        with open(out, "w") as fh:
            json.dump(report, fh, indent=2, default=str)
        print()
        print(ok("Saved to %s" % out))
    except OSError as exc:
        print(err("Could not save: %s" % exc))
        return 1
    return 0


def auto_report_path():
    stamp = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = "ipds_report_%s.json" % stamp
    candidates = []
    if IS_TERMUX:
        candidates.append("/sdcard/Download")
    candidates.append(os.path.join(os.path.expanduser("~"), "Download"))
    candidates.append(tempfile.gettempdir())
    for folder in candidates:
        if os.path.isdir(folder) and os.access(folder, os.W_OK):
            return os.path.join(folder, name)
    return os.path.join(tempfile.gettempdir(), name)


# ---------------------------------------------------------------------------
# Command: system tools check
# ---------------------------------------------------------------------------

TOOL_LIST = [
    ("termux-wifi-connectioninfo", "live Wi-Fi info", "pkg install termux-api"),
    ("termux-wifi-scaninfo", "nearby network scan", "pkg install termux-api"),
    ("termux-wifi-enable", "Wi-Fi radio on/off", "pkg install termux-api"),
    ("termux-notification", "desktop notifications", "pkg install termux-api"),
    ("termux-toast", "toast popups", "pkg install termux-api"),
    ("termux-clipboard-set", "copy to clipboard", "pkg install termux-api"),
    ("termux-battery-status", "battery readout", "pkg install termux-api"),
    ("termux-camera-photo", "still photos", "pkg install termux-api"),
    ("termux-sms-list", "read SMS", "pkg install termux-api"),
    ("termux-tts-speak", "text to speech", "pkg install termux-api"),
    ("ping", "latency probing", "pkg install iputils"),
    ("traceroute", "path discovery", "pkg install traceroute"),
    ("tracepath", "path discovery (alt)", "pkg install iputils"),
    ("ip", "routing / interface info", "pkg install iproute2"),
    ("arp", "ARP table", "pkg install net-tools"),
    ("nc", "sockets and raw ports", "pkg install netcat-openbsd"),
    ("curl", "HTTP transfers", "pkg install curl"),
    ("dig", "detailed DNS", "pkg install dnsutils"),
    ("nmap", "port scanning", "pkg install nmap"),
    ("openssl", "TLS debugging", "pkg install openssl-tool"),
    ("ssh", "remote shells", "pkg install openssh"),
    ("python3", "this app", "pkg install python"),
    ("git", "version control", "pkg install git"),
    ("jq", "JSON filtering", "pkg install jq"),
    ("ffmpeg", "audio/video", "pkg install ffmpeg"),
]


def cmd_sys(args=None):
    print(title("Tool Availability"))
    print(kv("Platform", platform.platform()))
    print(kv("Python", sys.version.split()[0]))
    print(kv("Termux", "yes" if IS_TERMUX else "no"))
    print(kv("Android", "yes" if IS_ANDROID else "no"))
    print()
    print(colorize(pad("TOOL", 28) + pad("STATUS", 10) + "PURPOSE", "bold"))
    print(rule("\u2500"))
    missing = []
    for tool, purpose, install in TOOL_LIST:
        if have(tool):
            print(pad(tool, 28) + pad(colorize("ready", "green"), 10) + purpose)
        else:
            missing.append((tool, install))
            print(pad(tool, 28) + pad(colorize("missing", "grey", dim=True), 10) + colorize(purpose, "grey"))
    print()
    if missing:
        print(section("Install hints"))
        seen = set()
        for tool, install in missing:
            if install in seen:
                continue
            seen.add(install)
            tools_for = [t for t, i in missing if i == install]
            print(bullet("%s  ->  %s" % (colorize(install, "bcyan"), ", ".join(tools_for))))
    else:
        print(ok("Every known tool is installed."))
    print()
    print(section("Storage"))
    for path, label in (("/sdcard/Download", "Downloads (/sdcard/Download)"),
                        (os.path.expanduser("~"), "Home")):
        if os.path.isdir(path):
            try:
                usage = shutil.disk_usage(path)
                print(kv(label, "%s free of %s" % (human_bytes(usage.free), human_bytes(usage.total))))
            except OSError:
                print(kv(label, "unavailable"))
    return 0


# ---------------------------------------------------------------------------
# Interactive menu
# ---------------------------------------------------------------------------

MENU_SECTIONS = [
    ("Wi-Fi", [
        ("1", "Connection details", cmd_wifi_info),
        ("2", "Scan nearby networks", cmd_wifi_scan),
        ("3", "Signal quality + advice", cmd_quality),
        ("4", "Live signal monitor", cmd_monitor),
        ("5", "Turn Wi-Fi off", cmd_wifi_off),
        ("6", "Turn Wi-Fi on", cmd_wifi_on),
    ]),
    ("Network", [
        ("7", "Public IP + geolocation", cmd_ip),
        ("8", "DNS resolver test", cmd_dns),
        ("9", "Latency / ping", cmd_latency),
        ("t", "Traceroute", cmd_trace),
        ("p", "TCP port scan", cmd_ports),
        ("l", "LAN discovery", cmd_lan),
        ("s", "Subnet calculator", cmd_subnet),
        ("m", "MAC vendor lookup", cmd_mac),
    ]),
    ("Tools", [
        ("h", "HTTP headers + security", cmd_headers),
        ("r", "Full diagnostic report", cmd_report),
        ("y", "Tool availability check", cmd_sys),
    ]),
]

SIMPLE_MENU = {
    "1": ("Connection details", cmd_wifi_info),
    "2": ("Scan nearby networks", cmd_wifi_scan),
    "3": ("Signal quality + advice", cmd_quality),
    "4": ("Live signal monitor", cmd_monitor),
    "5": ("Turn Wi-Fi off", cmd_wifi_off),
    "6": ("Turn Wi-Fi on", cmd_wifi_on),
    "7": ("Public IP + geolocation", cmd_ip),
    "8": ("DNS resolver test", cmd_dns),
    "9": ("Latency / ping", cmd_latency),
    "t": ("Traceroute", cmd_trace),
    "p": ("TCP port scan", cmd_ports),
    "l": ("LAN discovery", cmd_lan),
    "s": ("Subnet calculator", cmd_subnet),
    "m": ("MAC vendor lookup", cmd_mac),
    "h": ("HTTP headers + security", cmd_headers),
    "r": ("Full diagnostic report", cmd_report),
    "y": ("Tool availability check", cmd_sys),
}


def print_header():
    w = max(40, min(terminal_width(), 78))
    print()
    print(colorize(BOX["tl"] + BOX["h"] * (w - 2) + BOX["tr"], "bcyan"))
    print(colorize(BOX["v"], "bcyan") + pad(colorize("  %s  v%s" % (APP_NAME.upper(), APP_VERSION), "bcyan", bold=True), w - 2) + colorize(BOX["v"], "bcyan"))
    print(colorize(BOX["v"], "bcyan") + pad("  " + APP_FULLNAME, w - 2) + colorize(BOX["v"], "bcyan"))
    print(colorize(BOX["ml"] + BOX["h"] * (w - 2) + BOX["mr"], "bcyan"))
    ssid = "?"
    rssi = None
    try:
        data = get_wifi_info()
        ssid = str(_get(data, "ssid", default="?"))[:30]
        rssi = _get(data, "rssi")
    except WifiError:
        pass
    if rssi is not None:
        status = "  %s  %s %s dBm" % (ssid, signal_bar(rssi, 12), colorize(str(rssi), color_for_rssi(rssi), bold=True))
    else:
        status = colorize("  Wi-Fi details unavailable (install termux-api)", "grey")
    print(colorize(BOX["v"], "bcyan") + pad(status, w - 2) + colorize(BOX["v"], "bcyan"))
    print(colorize(BOX["bl"] + BOX["h"] * (w - 2) + BOX["br"], "bcyan"))


def print_menu():
    w = max(40, min(terminal_width(), 78))
    twocol = w >= 74
    for name, items in MENU_SECTIONS:
        print()
        print(section(name))
        if twocol and len(items) % 2 == 0 and name != "Tools":
            half = len(items) // 2
            for left, right in zip(items[:half], items[half:]):
                c1 = "  " + colorize(left[0], "byellow", bold=True) + ") " + pad(left[1], 28)
                c2 = "  " + colorize(right[0], "byellow", bold=True) + ") " + right[1]
                print(c1 + c2)
        else:
            for key, label, _ in items:
                print("  " + colorize(key, "byellow", bold=True) + ") " + label)
    print()
    print(rule())
    print("  " + colorize("? / help", "grey") + "  " + colorize("c / clear", "grey") + "  " +
          colorize("q / quit", "grey") + "  " + colorize("Ctrl-C", "grey") + " " + colorize("cancel", "grey"))


def launch_menu_choice(key):
    entry = SIMPLE_MENU.get(key)
    if not entry:
        return False
    label, func = entry
    print()
    try:
        ns = argparse.Namespace()
        if func is cmd_monitor:
            ns.seconds = ask_int("Monitor how many seconds", 60)
            ns.interval = ask_int("Sample interval (seconds)", 3)
            ns.threshold = ask_int("Alert below (dBm)", RSSI_WEAK)
        elif func is cmd_dns:
            ns.domain = ask_text("Domain to resolve", "example.com")
        elif func is cmd_latency:
            ns.host = ask_text("Host to ping (blank = auto)", "") or None
        elif func is cmd_trace:
            ns.host = ask_text("Trace target", "1.1.1.1")
            ns.hops = 20
        elif func is cmd_ports:
            ns.host = ask_text("Scan host (blank = gateway)", "") or None
            rng = ask_text("Port range e.g. 80,443 or 1-1024 (blank = common)", "")
            ns.range = rng or None
        elif func is cmd_subnet:
            ns.cidr = ask_text("Network in CIDR (blank = auto)", "") or None
        elif func is cmd_mac:
            ns.mac = ask_text("MAC address (blank = show ARP table)", "") or None
        elif func is cmd_headers:
            ns.url = ask_text("URL", "https://example.com")
        elif func is cmd_report:
            ns.out = ask_text("Save JSON to (blank = auto)", "") or None
        func(ns)
    except KeyboardInterrupt:
        print()
        print(info("Cancelled."))
    except Exception as exc:  # never let one subcommand kill the menu
        print()
        print(err("Unexpected error: %s: %s" % (type(exc).__name__, exc)))
    return True


def ask_text(prompt, default=""):
    try:
        raw = input("  " + colorize(prompt, "cyan") + " [" + colorize(default, "grey") + "]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise
    return raw or default


def ask_int(prompt, default):
    raw = ask_text(prompt, str(default))
    try:
        return int(raw)
    except ValueError:
        print(warn("Not a number - using %s" % default))
        return default


def interactive_menu():
    while True:
        try:
            print_header()
            print_menu()
            print()
            raw = input(colorize("ipds> ", "bgreen", bold=True) + colorize("[1-9 / letters]", "grey") + " ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            print(colorize("Bye!", "cyan"))
            return 0
        if not raw:
            continue
        key = raw.lower()
        if key in ("q", "quit", "exit"):
            print(colorize("Bye!", "cyan"))
            return 0
        if key in ("?", "help"):
            print_help()
            continue
        if key in ("c", "clear"):
            os.system("clear" if have("clear") else "cls")
            continue
        if not launch_menu_choice(key):
            print(warn("Unknown choice %r - try ? for help" % raw))
        print()
        pause()


def print_help():
    print(title("Help"))
    print(info("Pick a number or letter and press Enter. Every command can also be run"))
    print(info("directly from the shell - run:  python3 ipds.py --help"))
    print()
    for name, items in MENU_SECTIONS:
        print(section(name))
        for key, label, _ in items:
            print("  " + colorize(pad(key, 3), "byellow", bold=True) + label)
    print()
    print(section("Requirements"))
    print(bullet("Wi-Fi commands need termux-api + the Termux:API Android app."))
    print(bullet("Grant Location permission to Termux:API or scans return empty results."))
    print(bullet("Everything else works with plain Python 3 - no third-party packages."))


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------

COMMANDS = {
    "data": (cmd_wifi_info, "wifi-info"),
    "wifi-info": (cmd_wifi_info, "data"),
    "wifi": (cmd_wifi_info, None),
    "scan": (cmd_wifi_scan, "wifi-scan"),
    "wifi-scan": (cmd_wifi_scan, "scan"),
    "wifi-off": (cmd_wifi_off, None),
    "wifi-on": (cmd_wifi_on, None),
    "quality": (cmd_quality, None),
    "monitor": (cmd_monitor, None),
    "ip": (cmd_ip, "public-ip"),
    "public-ip": (cmd_ip, "ip"),
    "dns": (cmd_dns, None),
    "latency": (cmd_latency, "ping"),
    "ping": (cmd_latency, "latency"),
    "trace": (cmd_trace, "traceroute"),
    "traceroute": (cmd_trace, "trace"),
    "ports": (cmd_ports, "port-scan"),
    "port-scan": (cmd_ports, "ports"),
    "lan": (cmd_lan, None),
    "subnet": (cmd_subnet, None),
    "mac": (cmd_mac, None),
    "headers": (cmd_headers, None),
    "report": (cmd_report, None),
    "sys": (cmd_sys, "tools"),
    "tools": (cmd_sys, "sys"),
}

ALIASES_HELP = [
    ("data / wifi-info", "live Wi-Fi connection details"),
    ("scan / wifi-scan", "nearby networks"),
    ("wifi-off / wifi-on", "radio control"),
    ("quality", "signal verdict + advice"),
    ("monitor", "track signal over time"),
    ("ip / public-ip", "public IP + geolocation"),
    ("dns", "resolution speed per resolver"),
    ("latency / ping", "ping statistics"),
    ("trace / traceroute", "hop-by-hop path"),
    ("ports / port-scan", "TCP port scan"),
    ("lan", "discover hosts on your LAN"),
    ("subnet", "CIDR calculator"),
    ("mac", "MAC vendor lookup"),
    ("headers", "HTTP headers + security score"),
    ("report", "JSON diagnostic dump"),
    ("sys / tools", "installed tool check"),
]


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ipds.py",
        description="%s - %s" % (APP_FULLNAME, APP_VERSION),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run with no command for the interactive menu.\n\nCommands:\n" +
               "\n".join("  %-20s %s" % (name, desc) for name, desc in ALIASES_HELP) +
               "\n\nExamples:\n"
               "  python3 ipds.py data\n"
               "  python3 ipds.py monitor --seconds 120 --threshold -75\n"
               "  python3 ipds.py ports --host 192.168.1.1 --range 1-1024\n"
               "  python3 ipds.py report --out /sdcard/Download/net.json\n",
    )
    parser.add_argument("command", nargs="?", help="command to run (default: interactive menu)")
    parser.add_argument("--host", help="target host for latency/trace/ports")
    parser.add_argument("--domain", help="domain for the dns test")
    parser.add_argument("--range", help="port range, e.g. 1-1024 or 22,80,443")
    parser.add_argument("--cidr", help="subnet in CIDR form, e.g. 192.168.1.0/24")
    parser.add_argument("--mac", help="MAC address for vendor lookup")
    parser.add_argument("--url", help="URL for the header check")
    parser.add_argument("--out", help="output file for the report")
    parser.add_argument("--seconds", type=int, default=60, help="monitor duration (default 60)")
    parser.add_argument("--interval", type=int, default=3, help="monitor sample interval (default 3)")
    parser.add_argument("--threshold", type=int, default=RSSI_WEAK, help="monitor alert RSSI (default -80)")
    parser.add_argument("--hops", type=int, default=20, help="max traceroute hops (default 20)")
    parser.add_argument("--no-color", action="store_true", help="disable ANSI colours")
    parser.add_argument("--version", action="version", version="ipds.py " + APP_VERSION)
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.no_color or not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        # Keep colour when explicitly piped? No: respect standard practice.
        if args.no_color or os.environ.get("NO_COLOR") or not sys.stdout.isatty():
            C.disable()
    if not args.command:
        try:
            return interactive_menu()
        except Exception as exc:
            print(err("Fatal: %s: %s" % (type(exc).__name__, exc)), file=sys.stderr)
            return 1
    entry = COMMANDS.get(args.command.lower())
    if not entry:
        print(err("Unknown command %r" % args.command), file=sys.stderr)
        parser.print_usage(sys.stderr)
        print("\nKnown commands: " + ", ".join(sorted({c for c in COMMANDS})), file=sys.stderr)
        return 2
    func = entry[0]
    try:
        return func(args) or 0
    except KeyboardInterrupt:
        print()
        print(info("Interrupted."))
        return 130
    except Exception as exc:
        print(err("Error: %s: %s" % (type(exc).__name__, exc)), file=sys.stderr)
        if os.environ.get("IPDS_DEBUG"):
            raise
        return 1


if __name__ == "__main__":
    sys.exit(main())
