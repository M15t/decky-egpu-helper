import asyncio
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import time


PCI_DEVICES = Path("/sys/bus/pci/devices")
BACKLIGHT = Path("/sys/class/backlight")
DRM_CLASS = Path("/sys/class/drm")
AMD_VENDOR = "1002"
# RX 6600 (Navi 23) and RX 9070 / 9070 XT (Navi 48).
EGPU_DEVICES = ("73ff", "73bf", "7550")
SERVICE = "egpu-gamescope-fix.service"
TARGET = "gamescope-session.target"
SETTINGS_FILE = "settings.json"
BACKLIGHT_POLL_SEC = 2
AUTO_SWITCH_POLL_SEC = 2
# Matches the auto-fix script's wait for amdgpu/DRM to finish after the driver binds.
AUTO_SWITCH_SETTLE_SEC = 3
# The auto-fix touches its marker just before restarting; an arrival this soon after is its boot restart.
AUTOFIX_GRACE_SEC = 30
# How long after losing a displaying eGPU a stuck Steam shutdown is cut short.
EGPU_LOST_WINDOW_SEC = 120
# A BAR resize or a resume also takes the card away for some seconds; only a longer absence is a loss.
EGPU_GONE_NOTICE_SEC = 15
STEAM_UNIT = "steam-launcher.service"
RADEON_BRACKET = re.compile(r"\[([^\]]*Radeon[^\]]*)\]", re.IGNORECASE)


AMDGPU_IDS = Path("/usr/share/libdrm/amdgpu.ids")


def marketing_name(device):
    """libdrm's name for the device ID and revision, the one Mesa reports.

    lspci and pci.ids name only the chip family ("RX 6800/6800 XT / 6900 XT").
    """
    try:
        product = (device / "device").read_text().strip().removeprefix("0x").upper()
        revision = (device / "revision").read_text().strip().removeprefix("0x").upper()
        lines = AMDGPU_IDS.read_text().splitlines()
    except (FileNotFoundError, OSError):
        return None
    for line in lines:
        fields = [field.strip() for field in line.split(",", 2)]
        if len(fields) == 3 and fields[0].upper() == product and fields[1].upper() == revision:
            return short_gpu_name(fields[2])
    return None


def gpu_label(device):
    name = marketing_name(device)
    if name:
        return name
    for path in (
        device / "drm",
        Path("/sys/class/drm"),
    ):
        if not path.exists():
            continue
        for node in path.iterdir():
            if not node.name.startswith("card") or "-" in node.name:
                continue
            for name in ("device/label", "label"):
                try:
                    label = (node / name).read_text().strip()
                except FileNotFoundError:
                    continue
                if label:
                    return short_gpu_name(label)
    for name in ("label", "model", "product"):
        try:
            label = (device / name).read_text().strip()
        except FileNotFoundError:
            continue
        if label:
            return short_gpu_name(label)
    return None


LSPCI_GPU = re.compile(
    r"^(?:([0-9a-f:.]+)\s+)?(?:VGA compatible controller|3D controller|Display controller)"
    rf"\s+\[[0-9a-f]+\]:\s+(.+?)\s+\[{AMD_VENDOR}:(?:{'|'.join(EGPU_DEVICES)})\]",
    re.IGNORECASE | re.MULTILINE,
)


def parse_lspci_names(output):
    names = {}
    for match in LSPCI_GPU.finditer(output or ""):
        address, name = match.group(1), match.group(2).strip()
        if not name:
            continue
        short = short_gpu_name(name)
        if address:
            names[address] = short
            if ":" in address:
                names[address.split(":", 1)[1]] = short
        names["egpu"] = short
    return names


def short_gpu_name(name):
    if not name:
        return None
    text = " ".join(name.split())
    bracket = RADEON_BRACKET.search(text)
    haystack = bracket.group(1) if bracket else text
    haystack = re.sub(r"^(?:AMD(?:/ATI)?\s+)?Radeon\s+", "", haystack, flags=re.IGNORECASE)
    parts = [part.strip() for part in haystack.split("/") if part.strip()]
    if not parts:
        return text
    prefix, candidates = "RX", []
    for part in parts:
        match = re.match(r"(RX)\s+(.*)$", part, re.IGNORECASE)
        if match:
            prefix, part = match.group(1).upper(), match.group(2)
        candidates.append(part)
    chosen = next((part for part in candidates if re.search(r"\bXT\b", part, re.IGNORECASE)), candidates[-1])
    if not re.match(r"RX\b", chosen, re.IGNORECASE):
        chosen = f"{prefix} {chosen}"
    return " ".join(chosen.split())


def apply_lspci_names(devices, output):
    names = parse_lspci_names(output)
    for device in devices:
        if device.get("name"):
            continue
        address = device.get("address") or ""
        device["name"] = (
            names.get(address)
            or names.get(address.split(":", 1)[-1])
            or names.get("egpu")
        )
    return devices


def bar_sizes(device):
    """(BAR 0 size, largest size the card can resize it to) in bytes; None when unknown."""
    try:
        start, end = (int(field, 16) for field in (device / "resource").read_text().split()[:2])
        sizes = int((device / "resource0_resize").read_text().strip(), 16)
    except (OSError, ValueError):
        return None, None
    # Bit n of resource0_resize means a 2^(n + 20) byte BAR is supported.
    return (end - start + 1 if end else None), (1 << (sizes.bit_length() + 19) if sizes else None)


def gpu_status():
    devices = []
    # An unavailable sysfs is an error, not a disconnected GPU.
    for device in PCI_DEVICES.iterdir():
        try:
            vendor = (device / "vendor").read_text().strip().lower()
            product = (device / "device").read_text().strip().lower()
            if not is_egpu_id(vendor, product):
                continue
            driver = device / "driver"
            devices.append({
                "address": device.name,
                # Removing and adding the device back, as the sleep hook does,
                # gives it a new sysfs node.
                "node": device.stat().st_ino,
                "driver": driver.resolve().name if driver.exists() else None,
                # amdgpu binds seconds before it registers the DRM card. Gamescope
                # started in between enumerates only the built-in GPU.
                "drm": any((device / "drm").glob("card*")),
                "name": gpu_label(device),
            })
            devices[-1]["bar"], devices[-1]["bar_max"] = bar_sizes(device)
        except FileNotFoundError:
            # Hot-unplug can remove a device between reads.
            continue
    return devices


def gpu_ready(device):
    return device.get("driver") == "amdgpu" and device.get("drm", False)


def drives_display(address):
    # An enabled connector shows scanout on this GPU, not where games render.
    for card in (PCI_DEVICES / address / "drm").glob("card*"):
        for connector in card.glob(f"{card.name}-*"):
            try:
                if (connector / "enabled").read_text().strip() == "enabled":
                    return True
            except OSError:
                continue
    return False


def autofix_marker():
    return Path(f"/run/user/{os.geteuid()}/egpu-gamescope-restarted")


def autofix_restarted_recently():
    try:
        return time.time() - autofix_marker().stat().st_mtime < AUTOFIX_GRACE_SEC
    except FileNotFoundError:
        return False


def game_running(proc=Path("/proc")):
    # Steam starts every game, non-Steam shortcuts included, through "reaper SteamLaunch".
    for cmdline in proc.glob("[0-9]*/cmdline"):
        try:
            if b"SteamLaunch" in cmdline.read_bytes():
                return True
        except OSError:
            continue
    return False


USB_DEVICES = Path("/sys/bus/usb/devices")


def usb_dock_present():
    # Without a USB4 link, a TB5 dock still enumerates its USB2 hub controller.
    for product in USB_DEVICES.glob("*/product"):
        try:
            if "TBT" in product.read_text():
                return True
        except OSError:
            continue
    return False


def is_egpu_id(vendor, product):
    return vendor == f"0x{AMD_VENDOR}" and product.removeprefix("0x") in EGPU_DEVICES


def sys_int(path):
    try:
        return int(Path(path).read_text().strip())
    except (FileNotFoundError, OSError, ValueError):
        return None


def pci_ids_for(path):
    current = Path(path).resolve()
    for parent in (current, *current.parents):
        vendor = parent / "vendor"
        device = parent / "device"
        if vendor.exists() and device.exists():
            try:
                return (
                    vendor.read_text().strip().lower(),
                    device.read_text().strip().lower(),
                )
            except (FileNotFoundError, OSError):
                return None
    return None


def is_egpu_backlight(node):
    ids = pci_ids_for(node)
    return ids is not None and is_egpu_id(*ids)


def internal_backlight_node():
    if not BACKLIGHT.exists():
        return None
    nodes = sorted(path for path in BACKLIGHT.iterdir() if path.is_dir())
    internal = [node for node in nodes if not is_egpu_backlight(node)]
    preferred = [node for node in internal if node.name.startswith("amdgpu_bl")]
    return (preferred or internal or [None])[0]


def egpu_displays():
    return any(gpu_ready(device) and drives_display(device["address"]) for device in gpu_status())


def stranded_panel():
    """The built-in eDP that Gamescope on the eGPU left lit, as (PCI address, connector).

    The iGPU never takes this panel over from the firmware: DRM reports it disabled,
    yet it keeps the boot logo lit, and backlight writes reach no hardware.
    """
    if not egpu_displays():
        return None
    for connector in DRM_CLASS.glob("card*-eDP-*"):
        try:
            device = connector.resolve().parents[2]
            if is_egpu_id(*(pci_ids_for(device) or ("", ""))):
                continue
            if (connector / "enabled").read_text().strip() == "disabled":
                return device.name, connector.name.split("-", 1)[1]
        except (OSError, IndexError):
            continue
    return None


async def release_panel(address, connector):
    # One modeset then close: amdgpu disables the pipe and runs the eDP power-off sequence.
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/modetest", "-M", "amdgpu", "-D", f"pci:{address}", "-s", f"{connector}:#0",
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL, env=clean_env(),
    )
    try:
        await asyncio.wait_for(process.wait(), timeout=10)
    except asyncio.TimeoutError:
        process.kill()


def read_backlight(node):
    brightness = sys_int(node / "brightness")
    maximum = sys_int(node / "max_brightness")
    actual = sys_int(node / "actual_brightness")
    if brightness is None and actual is None:
        raise FileNotFoundError(str(node / "brightness"))
    return {
        "node": node.name,
        "path": str(node),
        "brightness": actual if actual is not None else brightness,
        "requested": brightness,
        "max": maximum,
    }


def write_backlight(node, value):
    (node / "brightness").write_text(str(int(value)))


def default_restore(maximum):
    if not maximum:
        return 1
    return max(1, int(maximum * 0.4))


def settings_dir():
    return Path(os.environ.get("DECKY_PLUGIN_SETTINGS_DIR") or ".")


def settings_path():
    return settings_dir() / SETTINGS_FILE


def load_settings():
    try:
        data = json.loads(settings_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        data = {}
    saved = data.get("saved_brightness")
    try:
        saved = int(saved) if saved is not None else None
    except (TypeError, ValueError):
        saved = None
    tv = data.get("tv")
    if not (isinstance(tv, dict) and isinstance(tv.get("ip"), str) and isinstance(tv.get("key"), str)):
        tv = None
    return {
        "backlight_off": bool(data.get("backlight_off", False)),
        "saved_brightness": saved if saved and saved > 0 else None,
        "tv": tv,
        "tv_wake": bool(data.get("tv_wake")) and tv is not None,
        "auto_switch": bool(data.get("auto_switch", False)),
    }


def save_settings(settings):
    settings_dir().mkdir(parents=True, exist_ok=True)
    settings_path().write_text(json.dumps({
        "backlight_off": bool(settings.get("backlight_off")),
        "saved_brightness": settings.get("saved_brightness"),
        "auto_switch": bool(settings.get("auto_switch")),
        "tv": settings.get("tv"),
        "tv_wake": bool(settings.get("tv_wake")),
    }))


def backlight_status(settings=None):
    settings = settings if settings is not None else load_settings()
    node = internal_backlight_node()
    if node is None:
        return {
            "available": False,
            "off": bool(settings.get("backlight_off")),
            "brightness": None,
            "max": None,
            "saved": settings.get("saved_brightness"),
            "node": None,
            "error": "No internal backlight node",
        }
    try:
        current = read_backlight(node)
    except (FileNotFoundError, OSError, ValueError) as failure:
        return {
            "available": False,
            "off": bool(settings.get("backlight_off")),
            "brightness": None,
            "max": None,
            "saved": settings.get("saved_brightness"),
            "node": node.name,
            "error": str(failure) or "Could not read backlight",
        }
    return {
        "available": True,
        "off": bool(settings.get("backlight_off")),
        "brightness": current["brightness"],
        "max": current["max"],
        "saved": settings.get("saved_brightness"),
        "node": current["node"],
        "error": None,
    }


def restore_level(settings, maximum):
    restore = settings.get("saved_brightness") or default_restore(maximum)
    if maximum is not None:
        restore = min(restore, maximum)
    return max(1, restore)


def apply_backlight(off, settings=None):
    settings = dict(settings if settings is not None else load_settings())
    node = internal_backlight_node()
    if node is None:
        raise FileNotFoundError("No internal backlight node")
    current = read_backlight(node)
    if off:
        level = current["requested"]
        if level is None:
            level = current["brightness"]
        if level and level > 0:
            settings["saved_brightness"] = level
        write_backlight(node, 0)
        settings["backlight_off"] = True
    else:
        write_backlight(node, restore_level(settings, current["max"]))
        settings["backlight_off"] = False
    save_settings(settings)
    return settings


async def systemctl(*args):
    if os.geteuid() == 0:
        raise RuntimeError("This plugin must run without the root flag.")
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.pop("LD_PRELOAD", None)
    runtime = f"/run/user/{os.geteuid()}"
    env["XDG_RUNTIME_DIR"] = runtime
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime}/bus"
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/systemctl", "--user", *args,
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=8)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise
    if process.returncode:
        raise RuntimeError(stderr.decode(errors="replace").strip() or "systemctl failed")
    return stdout.decode(errors="replace")


async def unit_status(unit):
    output = await systemctl(
        "show", unit, "--property=LoadState,ActiveState,SubState,Result,UnitFileState",
    )
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


FIELD = re.compile(
    r"(?<![A-Za-z-])(type|name|vendor|uuid|status|rx speed|tx speed|generation|power|powering):\s+(\S.*?)\s*$",
    re.IGNORECASE,
)


def compact_speed(value):
    if not value:
        return None
    match = re.search(r"(\d+(?:\.\d+)?\s*Gb/s)", value, re.IGNORECASE)
    return match.group(1) if match else None


def link_speed(device):
    rx, tx = compact_speed(device.get("rx speed")), compact_speed(device.get("tx speed"))
    if rx and tx and rx != tx:
        return f"{rx} RX · {tx} TX"
    return rx or tx


def output_preview(output):
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return " | ".join(lines)[:180]


def parse_bolt_devices(output):
    devices = []
    current = {}
    # boltctl uses tree prefixes and may emit terminal color sequences.
    # LC_ALL=C can replace box-drawing characters with "?".
    # Plugin pipes can add garbage before the key; match the key anywhere on the line.
    output = re.sub(r"\x1b\[[0-9;]*m", "", output)
    for raw in output.splitlines():
        line = raw.replace("\r", "").strip()
        field = FIELD.search(line)
        if not field:
            continue
        key, value = field.group(1).lower(), field.group(2).strip()
        if key == "type" and current:
            devices.append(current)
            current = {}
        current[key] = value
    if current:
        devices.append(current)
    if output.strip() and not devices:
        raise ValueError(f"Unrecognized boltctl output: {output_preview(output)}")
    result = []
    for device in devices:
        if device.get("type") == "host":
            continue
        if not device.get("uuid") or not device.get("status"):
            raise ValueError(f"Incomplete boltctl device status: {output_preview(output)}")
        result.append({
            "id": device["uuid"],
            "name": " ".join(filter(None, (device.get("vendor"), device.get("name"))))
                    or "Thunderbolt device",
            "status": device["status"].lower(),
            "generation": device.get("generation") or None,
            "link": link_speed(device),
            "power": device.get("power") or device.get("powering"),
        })
    return result


async def bolt_status():
    try:
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/boltctl", "list",
            env=clean_env(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                process.kill()
            await process.communicate()
            raise
        if process.returncode:
            raise RuntimeError(
                stderr.decode(errors="replace").strip() or "boltctl failed."
            )
        return {
            "available": True,
            "devices": parse_bolt_devices(stdout.decode(errors="replace")),
            "error": None,
        }
    except FileNotFoundError:
        error = "boltctl is not installed."
    except asyncio.TimeoutError:
        error = "boltctl timed out. Check the boltd service."
    except (OSError, RuntimeError, ValueError) as failure:
        error = str(failure)
    return {"available": False, "devices": [], "error": error}


def clean_env():
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.pop("LD_PRELOAD", None)
    env.update({"LC_ALL": "C.UTF-8", "TERM": "dumb", "NO_COLOR": "1"})
    return env


async def pci_scan():
    # Authorized Thunderbolt is not PCI enumeration. lspci reads config space
    # and is the same poke that makes the eGPU appear on this hardware.
    try:
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/lspci", "-Dnn",
            env=clean_env(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                process.kill()
            await process.communicate()
            raise
        if process.returncode:
            raise RuntimeError(stderr.decode(errors="replace").strip() or "lspci failed.")
        return {"ran": True, "error": None, "output": stdout.decode(errors="replace")}
    except FileNotFoundError:
        error = "lspci is not installed."
    except asyncio.TimeoutError:
        error = "lspci timed out."
    except (OSError, RuntimeError) as failure:
        error = str(failure)
    return {"ran": False, "error": error, "output": ""}


AUTOFIX_DIR = Path(__file__).resolve().parent / "autofix"
MANAGED = "# Managed by eGPU Helper."


def autofix_files(home):
    script = (AUTOFIX_DIR / "egpu-gamescope-fix.sh").read_text().replace(
        "@EGPU_ID@", f"{AMD_VENDOR}:({'|'.join(EGPU_DEVICES)})",
    )
    return [
        (home / ".local/bin/egpu-gamescope-fix.sh", script, 0o755),
        (home / ".config/systemd/user" / SERVICE, (AUTOFIX_DIR / SERVICE).read_text(), 0o644),
    ]


SHADERS_DIR = Path(__file__).resolve().parent / "shaders"
SHADER_DROPIN = "egpu-helper-shaders.conf"
STEAM_DROPIN = "egpu-helper-steam.conf"


def shader_files(home):
    script = (SHADERS_DIR / "egpu-shader-swap.py").read_text().replace("@EGPU_DEVICES@", ",".join(EGPU_DEVICES))
    return [
        (home / ".local/bin/egpu-shader-swap.py", script, 0o755),
        (home / ".config/systemd/user/gamescope-session.service.d" / SHADER_DROPIN,
         (SHADERS_DIR / SHADER_DROPIN).read_text(), 0o644),
        (home / ".config/systemd/user/steam-launcher.service.d" / STEAM_DROPIN,
         (SHADERS_DIR / STEAM_DROPIN).read_text(), 0o644),
    ]


def swap_script(home):
    """The shader swap script as a module, so the plugin reads Steam's layout the same way it does."""
    spec = importlib.util.spec_from_file_location("egpu_shader_swap", SHADERS_DIR / "egpu-shader-swap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.EGPU_DEVICES = tuple(f"0x{device}" for device in EGPU_DEVICES)
    module.STEAM = home / ".local/share/Steam"
    module.STATE = home / ".local/share/egpu-helper/shaders"
    return module


def dir_size(path):
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def profile_label(profile, chips):
    if profile == "igpu":
        return "Built-in GPU"
    device = profile.removeprefix("egpu-")
    return f"eGPU · {chips.get(device, device)}"


def game_names(steamapps):
    names = {}
    for manifest in steamapps.glob("appmanifest_*.acf"):
        try:
            match = re.search(r'"name"\s+"([^"]*)"', manifest.read_text(errors="replace"))
        except OSError:
            continue
        if match:
            names[manifest.stem.removeprefix("appmanifest_")] = match.group(1)
    return names


def shortcuts(steam):
    """Name and last play time per app ID of every non-Steam shortcut, from the binary shortcuts.vdf."""
    found = {}
    for path in steam.glob("userdata/*/config/shortcuts.vdf"):
        # appid is each shortcut's first field, so each part after the split holds one shortcut.
        for part in path.read_bytes().split(b"\x02appid\x00")[1:]:
            name = re.search(rb"\x01AppName\x00([^\x00]*)\x00", part, re.IGNORECASE)
            played = re.search(rb"\x02LastPlayTime\x00(.{4})", part, re.IGNORECASE | re.DOTALL)
            found[str(int.from_bytes(part[:4], "little"))] = (
                name and name.group(1).decode(errors="replace"),
                int.from_bytes(played.group(1), "little") if played else 0,
            )
    return found


def vdf_last_played(text):
    """(app ID, LastPlayed) pairs of a text VDF. An app's block can hold nested blocks before LastPlayed."""
    blocks, key = [], None
    for match in re.finditer(r'"((?:\\.|[^"\\])*)"|[{}]', text):
        token = match.group(0)
        if token == "{":
            blocks.append(key)
            key = None
        elif token == "}":
            if blocks:
                blocks.pop()
            key = None
        elif key is None:
            key = match.group(1)
        else:
            if key == "LastPlayed" and blocks and (blocks[-1] or "").isdigit() and match.group(1).isdigit():
                yield blocks[-1], int(match.group(1))
            key = None


def last_played(steam):
    """Newest last play time per app ID: Steam games from localconfig.vdf, shortcuts from shortcuts.vdf."""
    played = {}
    for config in steam.glob("userdata/*/config/localconfig.vdf"):
        try:
            text = config.read_text(errors="replace")
        except OSError:
            continue
        for appid, stamp in vdf_last_played(text):
            played[appid] = max(played.get(appid, 0), stamp)
    for appid, (_, stamp) in shortcuts(steam).items():
        if stamp:
            played[appid] = max(played.get(appid, 0), stamp)
    return played


def removed_shortcut(appid, shortcut_ids):
    # Steam sets the top bit in a shortcut's app ID, and keeps its shader cache after the shortcut is removed.
    return int(appid) >= 1 << 31 and appid not in shortcut_ids


def game_installed(libraries, appid, shortcut_ids):
    # A library on an unplugged drive is not listed, so its games look uninstalled.
    return appid in shortcut_ids or any((lib / f"appmanifest_{appid}.acf").exists() for lib in libraries)


def shader_info(swap):
    """Shader copies per GPU profile and per game, across every Steam library."""
    libraries = swap.libraries()
    active = next((p for p in (linked_profile(swap, lib) for lib in libraries) if p), None)
    chips = swap.chip_names()
    played = last_played(swap.STEAM)
    linked = shortcuts(swap.STEAM)
    # A game's cache can sit in another library than its manifest.
    names = {appid: name for appid, (name, _) in linked.items() if name}
    names |= {appid: name for steamapps in libraries for appid, name in game_names(steamapps).items()}
    totals, games = {}, {}
    for steamapps in libraries:
        for folder in steamapps.glob("shadercache.*"):
            profile = folder.name.removeprefix("shadercache.")
            if folder.is_symlink() or not folder.is_dir() or not re.fullmatch(swap.PROFILE, profile):
                continue
            for game in folder.iterdir():
                if not game.name.isdigit() or game.is_symlink() or not game.is_dir():
                    continue
                size = dir_size(game)
                totals[profile] = totals.get(profile, 0) + size
                entry = games.setdefault(game.name, {
                    "appid": game.name, "name": names.get(game.name) or f"App {game.name}",
                    "last_played": played.get(game.name), "removed": removed_shortcut(game.name, linked),
                    "installed": game_installed(libraries, game.name, linked), "sizes": {},
                })
                entry["sizes"][profile] = entry["sizes"].get(profile, 0) + size
    profiles = sorted(set(totals) | ({active} if active else set()), key=lambda p: (p != active, p))
    return {
        "active": active,
        "profiles": [{"id": p, "label": profile_label(p, chips), "bytes": totals.get(p, 0)} for p in profiles],
        "games": sorted(games.values(), key=lambda g: -sum(g["sizes"].values())),
    }


def linked_profile(swap, steamapps):
    """Profile whose folder Steam reads in this library, from the shadercache symlink itself."""
    cache = steamapps / "shadercache"
    if not cache.is_symlink():
        return None
    match = swap.LINK_TARGET.fullmatch(os.readlink(cache))
    return match.group(1) if match else None


def delete_inactive_shaders(swap, appid):
    """Delete one game's shader copies for every GPU profile except the one Steam reads."""
    if not re.fullmatch(r"\d{1,10}", appid):
        raise ValueError("Invalid app ID")
    freed = 0
    for steamapps in swap.libraries():
        active = linked_profile(swap, steamapps)
        if not active:
            continue
        for folder in steamapps.glob("shadercache.*"):
            profile = folder.name.removeprefix("shadercache.")
            if profile == active or folder.is_symlink() or not re.fullmatch(swap.PROFILE, profile):
                continue
            game = folder / appid
            if game.is_dir() and not game.is_symlink():
                freed += dir_size(game)
                shutil.rmtree(game)
    return freed


def delete_uninstalled_shaders(swap, appid):
    """Delete every GPU's shader copy of one game that is no longer installed."""
    if not re.fullmatch(r"\d{1,10}", appid):
        raise ValueError("Invalid app ID")
    libraries = swap.libraries()
    if game_installed(libraries, appid, shortcuts(swap.STEAM)):
        raise RuntimeError("This game is installed.")
    freed = 0
    for steamapps in libraries:
        for folder in steamapps.glob("shadercache.*"):
            if folder.is_symlink() or not re.fullmatch(swap.PROFILE, folder.name.removeprefix("shadercache.")):
                continue
            game = folder / appid
            if game.is_dir() and not game.is_symlink():
                freed += dir_size(game)
                shutil.rmtree(game)
    return freed


def delete_stale_shaders(swap, days):
    """Delete every GPU's shader copy of each game last run more than `days` days ago, or of a removed shortcut."""
    played = last_played(swap.STEAM)
    linked = shortcuts(swap.STEAM)
    cutoff = time.time() - days * 86400
    freed = 0
    for steamapps in swap.libraries():
        for folder in steamapps.glob("shadercache.*"):
            if folder.is_symlink() or not folder.is_dir() or not re.fullmatch(swap.PROFILE, folder.name.removeprefix("shadercache.")):
                continue
            for game in folder.iterdir():
                stale = 0 < played.get(game.name, 0) < cutoff or game.name.isdigit() and removed_shortcut(game.name, linked)
                if stale and game.is_dir() and not game.is_symlink():
                    freed += dir_size(game)
                    shutil.rmtree(game)
    return freed


def managed_state(files):
    texts = [path.read_text() if path.is_file() else None for path, _, _ in files]
    if any(text is not None and MANAGED not in text for text in texts):
        return "foreign"
    if None in texts:
        return "missing"
    if all(text == content for text, (_, content, _) in zip(texts, files)):
        return "current"
    return "outdated"


def write_managed(files):
    for path, content, mode in files:
        if path.is_file():
            current = path.read_text()
            if current == content:
                continue
            backup = path.with_name(path.name + ".bak")
            # Keep the first backup: it is the hand-installed original.
            if MANAGED not in current and not backup.exists():
                backup.write_text(current)
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_name(path.name + ".tmp")
        staged.write_text(content)
        staged.chmod(mode)
        os.replace(staged, path)


def remove_managed(files):
    for path, _, _ in files:
        if path.is_file() and MANAGED in path.read_text():
            path.unlink()


TV_DIR = Path(__file__).resolve().parent / "tv"


def lgtv():
    spec = importlib.util.spec_from_file_location("lgtv", TV_DIR / "lgtv.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SLEEP_HOOK_DIR = Path(__file__).resolve().parent / "sleephook"
SLEEP_SERVICE = "egpu-sleep.service"
SLEEP_RULE = "90-egpu-helper.rules"
SLEEP_MODPROBE = "egpu-thunderbolt.conf"
SLEEP_SUDOERS = "egpu-helper.sudoers"
SLEEP_KEEP = "egpu-helper-keep.conf"
SLEEP_SCRIPT = Path("/etc/egpu-sleep/egpu-sleep.sh")
REBAR_TIMEOUT_SEC = 90
# Lives next to the installed sleep hook script while Keep dock linked is on.
KEEP_DOCK_NAME = "keep-dock"


def decky_user():
    """The user the plugin runs as; under sudo, the user who ran sudo."""
    if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        return os.environ["SUDO_USER"]
    return pwd.getpwuid(os.geteuid()).pw_name


def sleep_hook_files(root=Path("/")):
    script = (SLEEP_HOOK_DIR / "egpu-sleep.sh").read_text().replace(
        "@EGPU_ID@", f"^0x{AMD_VENDOR}:0x({'|'.join(EGPU_DEVICES)})$",
    )
    sudoers = (SLEEP_HOOK_DIR / SLEEP_SUDOERS).read_text().replace(
        "@USER@", decky_user()).replace("@SCRIPT@", str(SLEEP_SCRIPT))
    return [
        (root / SLEEP_SCRIPT.relative_to("/"), script, 0o755),
        (root / "etc/systemd/system" / SLEEP_SERVICE, (SLEEP_HOOK_DIR / SLEEP_SERVICE).read_text(), 0o644),
        (root / "etc/udev/rules.d" / SLEEP_RULE, (SLEEP_HOOK_DIR / SLEEP_RULE).read_text(), 0o644),
        (root / "etc/modprobe.d" / SLEEP_MODPROBE, (SLEEP_HOOK_DIR / SLEEP_MODPROBE).read_text(), 0o644),
        # SteamOS updates keep /etc files only when a keep list names them.
        (root / "etc/atomic-update.conf.d" / SLEEP_KEEP, (SLEEP_HOOK_DIR / SLEEP_KEEP).read_text(), 0o644),
        # sudo accepts a sudoers file that is not writable by others; 0644 keeps it readable
        # for the plugin's status check. The last matching rule wins and sudoers.d is read
        # in name order, so the name must sort after SteamOS's "wheel", whose rule asks
        # for a password.
        (root / "etc/sudoers.d/zz-egpu-helper", sudoers, 0o644),
    ]


async def resize_egpu_bar():
    """Ask the sleep hook to give a hot-plugged eGPU its full BAR.

    True when the card is being re-added, so the caller must not restart Gamescope now:
    the re-add is a new arrival. False when nothing was done and the caller goes on.
    """
    try:
        path, content, _ = sleep_hook_files()[-1]
        if not path.is_file() or path.read_text() != content:
            return False
        process = await asyncio.create_subprocess_exec(
            str(SUDO), "-n", str(SLEEP_SCRIPT), "rebar",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, cwd="/",
        )
    except OSError:
        return False
    try:
        await asyncio.wait_for(process.communicate(), timeout=REBAR_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        # The root script may still be moving the card; a restart now could land on it.
        process.kill()
        return True
    return process.returncode == 0


def sleep_hook_state():
    files = sleep_hook_files()
    state = managed_state(files)
    # A file added by a plugin update is missing until the user turns the hook on again.
    if state == "missing" and any(path.is_file() for path, _, _ in files):
        state = "outdated"
    return state, files[0][0].with_name(KEEP_DOCK_NAME).exists()


async def system_unit_enabled(unit):
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/systemctl", "--system", "show", unit, "--property=UnitFileState",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    stdout, _ = await asyncio.wait_for(process.communicate(), timeout=8)
    return stdout.decode(errors="replace").strip() == "UnitFileState=enabled"


async def sudo_python(password, script, *args):
    """Run a script as root with sudo. Game Mode has no polkit agent, so pkexec cannot prompt there."""
    process = await asyncio.create_subprocess_exec(
        str(SUDO), "-S", "-k", "-p", "", "--", "/usr/bin/python3", "-E", "-s", str(script), *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, cwd="/",
    )
    # Never kill an authorized root process mid-write.
    _, stderr = await process.communicate(f"{password}\n".encode())
    if not process.returncode:
        return
    text = stderr.decode(errors="replace").strip()
    if "incorrect password" in text or "no password was provided" in text:
        raise RuntimeError("Wrong password. You can try again.")
    raise RuntimeError(text[-2000:] or "System hook setup failed.")


SUDO = Path("/usr/bin/sudo")


def check_password(password):
    if type(password) is not str or not password or "\n" in password:
        raise ValueError("Enter the deck user's password.")


class Plugin:
    def __init__(self):
        self._restart_lock = asyncio.Lock()
        self._autofix_lock = asyncio.Lock()
        self._sleep_task = None
        self._sleep_error = None
        self._home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        self._cooldown_until = 0.0
        self._lspci_names = {}
        self._lspci_at = 0.0
        self._backlight_lock = asyncio.Lock()
        self._backlight_task = None
        # The stranded panel already switched off, so the poll runs modetest once per episode.
        self._panel_released = None
        self._settings = load_settings()
        # None until the first poll, so a GPU already up when the plugin loads is no arrival.
        self._egpu_ready = None
        self._switch_due = None
        # Nodes that got their one rebar from this process.
        self._rebar_tried = set()
        self._egpu_displayed = False
        self._egpu_lost_at = None
        self._egpu_gone_at = None
        self._ejected = False
        # Toasts the frontend has yet to fetch, and the kinds already raised for this arrival.
        self._notices = {}
        self._noticed = set()
        self._tv_task = None
        self._tv_note = None
        self._eject_task = None
        self._eject_note = None
        self._switch_task = None

    async def lspci_names(self):
        if self._lspci_names and time.monotonic() - self._lspci_at < 5:
            return self._lspci_names
        scan = await pci_scan()
        names = parse_lspci_names(scan.get("output") or "")
        if names or scan.get("ran"):
            self._lspci_names = names
            self._lspci_at = time.monotonic()
        return names

    async def named_gpus(self):
        devices = await asyncio.to_thread(gpu_status)
        if any(not device.get("name") for device in devices):
            names = await self.lspci_names()
            for device in devices:
                if device.get("name"):
                    continue
                address = device.get("address") or ""
                device["name"] = (
                    names.get(address)
                    or names.get(address.split(":", 1)[-1])
                    or names.get("egpu")
                )
        return devices

    async def get_bolt_status(self):
        result = await bolt_status()
        if result["available"] and any(device["status"] == "authorized" for device in result["devices"]):
            scan = await pci_scan()
            result["pci_scan"] = scan
            names = parse_lspci_names(scan.get("output") or "")
            if names or scan.get("ran"):
                self._lspci_names = names
                self._lspci_at = time.monotonic()
        else:
            result["pci_scan"] = None
        authorized = any(device["status"] == "authorized" for device in result["devices"])
        result["usb_fallback"] = not authorized and await asyncio.to_thread(usb_dock_present)
        try:
            gpus = await self.named_gpus()
            result["gpu_on_pci"] = bool(gpus)
            result["gpu_ready"] = any(gpu_ready(device) for device in gpus)
        except FileNotFoundError:
            # Missing sysfs is not "GPU unplugged". Leave PCI unknown.
            result["gpu_on_pci"] = None
            result["gpu_ready"] = None
        return result

    async def get_status(self):
        devices = await self.named_gpus()
        service, target = await asyncio.gather(unit_status(SERVICE), unit_status(TARGET))
        busy = self._restart_lock.locked() or time.monotonic() < self._cooldown_until
        ready = (
            target.get("ActiveState") == "active"
            and service.get("ActiveState") not in ("activating", "deactivating")
            and not busy
        )
        display = await asyncio.to_thread(
            lambda: any(drives_display(device["address"]) for device in devices),
        )
        return {
            "devices": devices,
            "egpu_display": display,
            "service": service,
            "target": target,
            "marker": autofix_marker().exists(),
            "busy": busy,
            "can_restart": ready,
        }

    async def restart_gamescope(self):
        if self._restart_lock.locked() or time.monotonic() < self._cooldown_until:
            raise RuntimeError("A restart was already requested. Please wait.")
        async with self._restart_lock:
            # Restart is also useful when PCI detection or the GPU driver is not ready.
            # Check the session after confirmation instead of trusting UI polling.
            service, target = await asyncio.gather(unit_status(SERVICE), unit_status(TARGET))
            if service.get("ActiveState") in ("activating", "deactivating"):
                raise RuntimeError("The automatic fix service is busy. Please wait.")
            if target.get("ActiveState") != "active":
                raise RuntimeError("No active Gamescope session to restart.")
            # Queue the job: restarting Steam can disconnect the frontend immediately.
            await systemctl("--no-block", "restart", TARGET)
            self._cooldown_until = time.monotonic() + 15
            return {"message": "Restart queued. Steam may disconnect while Gamescope restarts."}

    async def safe_remove(self):
        """Stop the session on the eGPU and remove the card, so the dock can be unplugged.

        Unplugging an eGPU that is in use wedges amdgpu until reboot.
        """
        if self._eject_task and not self._eject_task.done():
            raise RuntimeError("Safe remove is already running.")
        path, content, _ = sleep_hook_files()[-1]
        if not path.is_file() or path.read_text() != content:
            raise RuntimeError("Safe remove needs the current system hook. Turn it on in Setup.")
        if not any(gpu_ready(device) for device in await asyncio.to_thread(gpu_status)):
            raise RuntimeError("No eGPU to remove.")

        async def run():
            # The session restarts on the built-in GPU, so the caller's UI goes away; run detached.
            process = await asyncio.create_subprocess_exec(
                str(SUDO), "-n", str(SLEEP_SCRIPT), "eject",
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, cwd="/",
            )
            output, _ = await process.communicate()
            self._eject_note = "Safe to unplug" if process.returncode == 0 else (
                output.decode(errors="replace").strip().splitlines() or ["Safe remove failed"])[-1]
            if process.returncode != 0:
                self._ejected = False

        self._eject_note = None
        self._ejected = True
        self._eject_task = asyncio.create_task(run())
        return {"message": "Removing the eGPU. Unplug the dock once the built-in screen shows Steam."}

    async def get_eject_status(self):
        return {"busy": bool(self._eject_task and not self._eject_task.done()), "note": self._eject_note}

    async def _autofix_status(self):
        state = await asyncio.to_thread(lambda: managed_state(autofix_files(self._home)))
        unit = await unit_status(SERVICE)
        return {"state": state, "enabled": unit.get("UnitFileState") == "enabled"}

    async def get_autofix_status(self):
        async with self._autofix_lock:
            return await self._autofix_status()

    async def install_autofix(self):
        async with self._autofix_lock:
            await asyncio.to_thread(lambda: write_managed(autofix_files(self._home)))
            await systemctl("daemon-reload")
            # Enable only. Starting the unit would restart Gamescope now.
            await systemctl("enable", SERVICE)
            return await self._autofix_status()

    async def remove_autofix(self):
        async with self._autofix_lock:
            files = await asyncio.to_thread(autofix_files, self._home)
            if await asyncio.to_thread(managed_state, files) == "foreign":
                raise RuntimeError("The installed auto-fix was not made by this plugin. Install it first.")
            if (await unit_status(SERVICE)).get("LoadState") == "loaded":
                await systemctl("disable", SERVICE)
            await asyncio.to_thread(remove_managed, files)
            await systemctl("daemon-reload")
            return await self._autofix_status()

    async def get_version(self):
        return json.loads((Path(__file__).resolve().parent / "package.json").read_text())["version"]

    async def get_shader_status(self):
        return {"state": await asyncio.to_thread(lambda: managed_state(shader_files(self._home)))}

    async def get_shader_info(self):
        return await asyncio.to_thread(lambda: shader_info(swap_script(self._home)))

    async def delete_inactive_shaders(self, appid):
        if type(appid) is not str:
            raise ValueError("appid must be a string")
        freed = await asyncio.to_thread(lambda: delete_inactive_shaders(swap_script(self._home), appid))
        return {"freed": freed}

    async def delete_uninstalled_shaders(self, appid):
        if type(appid) is not str:
            raise ValueError("appid must be a string")
        freed = await asyncio.to_thread(lambda: delete_uninstalled_shaders(swap_script(self._home), appid))
        return {"freed": freed}

    async def delete_stale_shaders(self, days):
        if type(days) is not int or days < 1:
            raise ValueError("days must be a positive integer")
        freed = await asyncio.to_thread(lambda: delete_stale_shaders(swap_script(self._home), days))
        return {"freed": freed}

    async def set_shader_swap(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        async with self._autofix_lock:
            files = await asyncio.to_thread(shader_files, self._home)
            if enabled:
                await asyncio.to_thread(write_managed, files)
            else:
                # Steam keeps using the active GPU's cache through the symlink; nothing is merged back.
                await asyncio.to_thread(remove_managed, files)
            await systemctl("daemon-reload")
        return await self.get_shader_status()

    async def get_sleep_hook_status(self):
        error = self._sleep_error
        try:
            state, keep_dock = await asyncio.to_thread(sleep_hook_state)
            enabled = await system_unit_enabled(SLEEP_SERVICE)
        except (OSError, RuntimeError, asyncio.TimeoutError) as failure:
            state, keep_dock, enabled, error = None, False, False, str(failure) or type(failure).__name__
        busy = self._sleep_task is not None and not self._sleep_task.done()
        return {
            "state": state,
            "enabled": enabled,
            "keep_dock": keep_dock,
            "busy": busy,
            "error": error,
            "can_change": SUDO.is_file() and not busy,
        }

    async def set_sleep_hook(self, installed, password):
        if type(installed) is not bool:
            raise ValueError("installed must be a boolean")
        check_password(password)
        status = await self.get_sleep_hook_status()
        if not status["can_change"]:
            return status
        return self._start_sleep_installer(status, password, () if installed else ("--remove",))

    async def set_keep_dock(self, enabled, password):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        check_password(password)
        status = await self.get_sleep_hook_status()
        if not status["can_change"] or status["state"] != "current":
            return status
        return self._start_sleep_installer(status, password, ("--keep-dock", "on" if enabled else "off"))

    def _start_sleep_installer(self, status, password, args):
        self._sleep_error = None
        self._sleep_task = asyncio.create_task(self._run_sleep_installer(password, args))
        return {**status, "busy": True, "can_change": False, "error": None}

    async def _run_sleep_installer(self, password, args):
        try:
            await sudo_python(password, SLEEP_HOOK_DIR / "install.py", *args)
        except Exception as error:
            self._sleep_error = str(error) or type(error).__name__

    async def _main(self):
        if self._settings.get("backlight_off"):
            try:
                self._settings = await asyncio.to_thread(apply_backlight, True, self._settings)
            except (FileNotFoundError, OSError, PermissionError):
                pass
        self._backlight_task = asyncio.create_task(self._keep_backlight_off())
        self._switch_task = asyncio.create_task(self._auto_switch_loop())
        # Keep an installed auto-fix in step with the plugin's GPU list.
        try:
            async with self._autofix_lock:
                changed = False
                for files in await asyncio.to_thread(lambda: (autofix_files(self._home), shader_files(self._home))):
                    state = await asyncio.to_thread(managed_state, files)
                    # "missing" with some files present: an update added a file to a managed install.
                    if state == "outdated" or (state == "missing" and any(path.is_file() for path, _, _ in files)):
                        await asyncio.to_thread(write_managed, files)
                        changed = True
                if changed:
                    await systemctl("daemon-reload")
        except Exception:
            pass

    async def _unload(self):
        for task in (self._backlight_task, self._switch_task, self._tv_task):
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._backlight_task = self._switch_task = None

    async def get_auto_switch(self):
        enabled = bool(self._settings.get("auto_switch"))
        return {"enabled": enabled, "waiting": enabled and self._switch_due is not None}

    async def set_auto_switch(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        # The backlight lock also serializes every settings write.
        async with self._backlight_lock:
            settings = {**self._settings, "auto_switch": enabled}
            await asyncio.to_thread(save_settings, settings)
            self._settings = settings
        return await self.get_auto_switch()

    def _notify(self, kind, text):
        if self._settings.get("auto_switch") and kind not in self._noticed:
            self._noticed.add(kind)
            self._notices[kind] = text

    async def take_notices(self):
        # Losing the eGPU or switching to it restarts Steam, so toasts wait here until its UI is back.
        if time.monotonic() < self._cooldown_until:
            return []
        notices, self._notices = list(self._notices.values()), {}
        return notices

    async def _auto_switch_loop(self):
        while True:
            await asyncio.sleep(AUTO_SWITCH_POLL_SEC)
            try:
                await self._auto_switch_tick()
            except (OSError, RuntimeError, asyncio.TimeoutError):
                continue

    async def _auto_switch_tick(self):
        # Track sysfs nodes, not presence: across sleep the eGPU can be gone for
        # less than one poll.
        devices = [device for device in await asyncio.to_thread(gpu_status) if gpu_ready(device)]
        ready = {device["node"] for device in devices}
        if self._egpu_displayed and not ready:
            self._egpu_lost_at = time.monotonic()
        elif ready:
            self._egpu_lost_at = None  # Back, as after the sleep hook re-adds the card.
        # Boot, a replug and every resume (the sleep hook re-adds the card) count as arrivals.
        if ready and (self._egpu_ready is None or not ready <= self._egpu_ready):
            self._wake_tv()
            self._notices.clear()
            self._noticed.clear()
            self._ejected = False
        if ready:
            self._egpu_gone_at = None
        elif self._egpu_ready and not self._ejected:
            self._egpu_gone_at = time.monotonic()
        elif self._egpu_gone_at is not None and time.monotonic() - self._egpu_gone_at >= EGPU_GONE_NOTICE_SEC:
            self._egpu_gone_at = None
            self._notices.clear()
            self._notify("lost", "eGPU disconnected. If the dock is still plugged in, press its TB5 button.")
        self._egpu_displayed = bool(ready) and await asyncio.to_thread(egpu_displays)
        try:
            await self._end_stuck_steam()
        except (OSError, RuntimeError, asyncio.TimeoutError):
            pass  # Retried next tick; the arrival bookkeeping below must still run.
        if not ready:
            self._switch_due = None
        elif self._egpu_ready is not None and not ready <= self._egpu_ready:
            self._switch_due = time.monotonic() + AUTO_SWITCH_SETTLE_SEC
        self._egpu_ready = ready
        # A card that arrived outside Game Mode, or before this process started, can still have a small BAR.
        small = {d["node"] for d in devices if (d.get("bar") or 0) < (d.get("bar_max") or 0)}
        if small & self._rebar_tried:
            self._notify("bar", "Resizable BAR is not at full size, so games may run slower. "
                                "Reboot with the dock connected to try again.")
        small -= self._rebar_tried
        settling = self._switch_due is not None and time.monotonic() < self._switch_due
        if settling or (self._switch_due is None and not small):
            return
        if not self._settings.get("auto_switch"):
            self._switch_due = None
            return
        if await asyncio.to_thread(game_running):
            if self._switch_due is not None:
                self._notify("waiting", "eGPU is ready. Switching after you exit the game.")
            return
        self._notices.pop("waiting", None)
        autofix = await unit_status(SERVICE)
        if autofix.get("ActiveState") in ("activating", "deactivating") or autofix_restarted_recently():
            self._switch_due = None
            return  # The boot-time auto-fix is handling this arrival; a small BAR is retried after it.
        # rebar refuses outside Game Mode, and that refusal uses up its one try for this arrival.
        if (await unit_status(TARGET)).get("ActiveState") == "active":
            self._rebar_tried |= ready
            if await resize_egpu_bar():
                self._switch_due = None
                return  # The card is coming back with a full BAR; that arrival is handled next.
        if self._switch_due is None:
            return  # No arrival, only a small BAR that waits for Game Mode.
        self._switch_due = None
        # rebar may have restarted the session on the eGPU already.
        if await asyncio.to_thread(egpu_displays):
            return
        try:
            await self.restart_gamescope()
        except RuntimeError:
            pass  # Already restarting, or no Gamescope session to move.

    def _wake_tv(self):
        tv = self._settings.get("tv")
        if not (self._settings.get("tv_wake") and tv) or (self._tv_task and not self._tv_task.done()):
            return

        async def run():
            try:
                self._tv_note = await asyncio.to_thread(lgtv().wake, tv)
            except Exception as failure:
                self._tv_note = str(failure) or type(failure).__name__

        self._tv_task = asyncio.create_task(run())

    def _tv_status(self):
        tv = self._settings.get("tv")
        return {
            "paired": tv is not None,
            "ip": tv and tv.get("ip"),
            "input": tv and tv.get("input"),
            "enabled": bool(self._settings.get("tv_wake")),
            "busy": bool(self._tv_task and not self._tv_task.done()),
            "note": self._tv_note,
        }

    async def get_tv_status(self):
        return self._tv_status()

    async def pair_tv(self):
        """Find the LG TV on the LAN and pair; the TV asks the user to allow it."""
        if self._tv_task and not self._tv_task.done():
            return self._tv_status()
        try:
            tv = await asyncio.to_thread(lgtv().pair)
        except Exception as failure:
            self._tv_note = str(failure) or type(failure).__name__
            return self._tv_status()
        async with self._backlight_lock:
            settings = {**self._settings, "tv": tv, "tv_wake": True}
            await asyncio.to_thread(save_settings, settings)
            self._settings = settings
        self._tv_note = f"Paired with {tv['ip']}" + (f", input {tv['input']}" if tv["input"] else "")
        return self._tv_status()

    async def set_tv_wake(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        async with self._backlight_lock:
            settings = {**self._settings, "tv_wake": enabled and self._settings.get("tv") is not None}
            await asyncio.to_thread(save_settings, settings)
            self._settings = settings
        return self._tv_status()

    async def test_tv(self):
        self._wake_tv()
        return self._tv_status()

    async def _end_stuck_steam(self):
        """Cut short the Steam shutdown after the eGPU it drew on disappeared.

        Gamescope aborts at once, but Steam ignores SIGTERM on the lost GPU, so the
        session waits out the unit's 60 s stop timeout before restarting on the iGPU.
        """
        if self._egpu_lost_at is None:
            return
        if time.monotonic() - self._egpu_lost_at > EGPU_LOST_WINDOW_SEC or not self._settings.get("auto_switch"):
            self._egpu_lost_at = None
            return
        # Only after Gamescope crashed: a clean restart also stops Steam, and gets to finish.
        if (await unit_status("gamescope-session.service")).get("Result") != "core-dump":
            return
        if (await unit_status(STEAM_UNIT)).get("ActiveState") == "deactivating":
            self._egpu_lost_at = None
            await systemctl("kill", "--signal=SIGKILL", STEAM_UNIT)

    async def _keep_backlight_off(self):
        while True:
            await asyncio.sleep(BACKLIGHT_POLL_SEC)
            if not self._settings.get("backlight_off"):
                continue
            async with self._backlight_lock:
                if not self._settings.get("backlight_off"):
                    continue
                try:
                    node = internal_backlight_node()
                    if node is None:
                        continue
                    current = read_backlight(node)
                    if not await asyncio.to_thread(egpu_displays):
                        # Back on the built-in screen, as after losing the eGPU: give it light.
                        self._panel_released = None
                        if not current["requested"]:
                            write_backlight(node, restore_level(self._settings, current["max"]))
                        continue
                    panel = await asyncio.to_thread(stranded_panel)
                    # Never modeset mid-game; a game holds the panel lit until it exits.
                    if panel != self._panel_released and not (panel and await asyncio.to_thread(game_running)):
                        if panel:
                            await release_panel(*panel)
                        self._panel_released = panel
                    if (current["requested"] or 0) > 0:
                        write_backlight(node, 0)
                except (FileNotFoundError, OSError, PermissionError, ValueError):
                    continue

    async def get_backlight_status(self):
        return await asyncio.to_thread(backlight_status, self._settings)

    async def set_backlight_off(self, enabled: bool):
        async with self._backlight_lock:
            try:
                self._settings = await asyncio.to_thread(
                    apply_backlight, bool(enabled), self._settings,
                )
                # Turning the switch on releases a stranded panel on the next poll.
                self._panel_released = None
            except PermissionError as failure:
                status = backlight_status(self._settings)
                status["available"] = False
                status["error"] = str(failure) or "Permission denied writing backlight"
                return status
            except (FileNotFoundError, OSError, ValueError) as failure:
                status = backlight_status(self._settings)
                status["available"] = False
                status["error"] = str(failure) or "Could not set backlight"
                return status
            return backlight_status(self._settings)
