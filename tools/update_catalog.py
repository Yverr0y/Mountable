#!/usr/bin/env python3
"""Regenerate the multi-version entries of the Mountable image catalog.

Usage:
    update_catalog.py [--only GROUP[,GROUP...]] [--jobs N] [--timeout SEC]
                      [--dry-run] [CATALOG]

For each distribution it knows (see GROUPS at the end of this file) the
script reads the release directories and checksum files on the publisher's
servers or an official mirror and rewrites that distribution's entries so
that every edition and architecture lists

  * the newest release, and
  * the five newest major or long-term-support releases.

Checksums always come from the publisher's own checksum files. Sizes come
from those files or a HEAD request, and "mode" from the boot signature in the
image's first sector. End-of-life dates for the descriptions of older
releases come from endoflife.date.

Entries of distributions the script does not know are left untouched, and so
are those of a distribution whose servers could not be read. Hand-written
descriptions are kept for releases that are already in the catalog. Run
check_catalog.py --online afterwards.
"""

import argparse
import concurrent.futures
import datetime
import json
import os
import re
import sys
import time
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_catalog  # noqa: E402

MAJORS_KEPT = 5
ARCHES = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}
TIMEOUT = 45.0


class SourceError(Exception):
    """A server needed for a distribution could not be read."""


# --------------------------------------------------------------------------
# Network helpers

_pages = {}


def fetch(url):
    """Return the text at url, None if it does not exist (HTTP 404)."""
    if url in _pages:
        return _pages[url]
    error = None
    for attempt in range(4):
        try:
            with check_catalog._open(url, TIMEOUT) as response:
                text = response.read(8 * 1024 * 1024).decode("utf-8", "replace")
            break
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                text = None
                break
            error = exc
        except (urllib.error.URLError, OSError) as exc:
            error = exc
        time.sleep(2 * (attempt + 1))
    else:
        raise SourceError(f"cannot read {url}: {error}")
    _pages[url] = text
    return text


def listing(url):
    """Names linked from a directory index page, directories ending in '/'."""
    text = fetch(url)
    if text is None:
        return []
    names = []
    for href in re.findall(r'href="([^"?#]+)"', text):
        if href.startswith("./"):
            href = href[2:]
        if not href or href.startswith(("/", "..", "http:", "https:", "ftp:")):
            continue
        if href not in names:
            names.append(href)
    return names


def checksums(url):
    """Parse a checksum file into ({name: sha256}, {name: size})."""
    text = fetch(url)
    sums, sizes = {}, {}
    for line in (text or "").splitlines():
        match = re.match(r"^([0-9a-f]{64})\s+\*?(\S+)$", line)
        if match:
            sums[match.group(2)] = match.group(1)
            continue
        match = re.match(r"^SHA256 \((.+)\) = ([0-9a-f]{64})$", line)
        if match:
            sums[match.group(1)] = match.group(2)
            continue
        match = re.match(r"^# (\S+): (\d+) bytes$", line)
        if match:
            sizes[match.group(1)] = int(match.group(2))
    return sums, sizes


def version_key(text):
    return tuple(int(part) for part in re.findall(r"\d+", text))


_eol = {}


def eol_dates(product):
    """{cycle: end-of-life date} for a product on endoflife.date."""
    if product not in _eol:
        dates = {}
        try:
            for cycle in json.loads(fetch(f"https://endoflife.date/api/{product}.json") or "[]"):
                try:
                    dates[str(cycle["cycle"])] = datetime.date.fromisoformat(cycle["eol"])
                except (KeyError, TypeError, ValueError):
                    pass
        except (SourceError, ValueError):
            pass
        _eol[product] = dates
    return _eol[product]


# --------------------------------------------------------------------------
# Candidates
#
# A resolver returns a list of candidate images. Each is a dict with
#   base      family name of the x86_64 edition; also the key into META
#   arch      catalog architecture
#   category  catalog category id
#   order     position of the edition within its group
#   cycle     release series as text ("24.04", "13", "45"), unique per family
#   major     False for releases that do not count towards MAJORS_KEPT
#   version   version label shown in the app
#   url, sha256, and optionally size and eol (a date)

def candidate(base, arch, category, order, cycle, version, url, sha256,
              size=None, major=True, eol=None):
    return {"base": base, "arch": arch, "category": category, "order": order,
            "cycle": cycle, "version": version, "url": url, "sha256": sha256,
            "size": size, "major": major, "eol": eol}


# name, description, homepage, publisher for editions not yet in the catalog.
# Editions that are in the catalog keep the values of their newest entry.
META = {
    "ubuntu-desktop": ("Ubuntu Desktop", "Popular general-purpose desktop; live session and installer",
                       "https://ubuntu.com/desktop", "Canonical"),
    "ubuntu-server": ("Ubuntu Server", "Live installer for Ubuntu Server; works offline or with network",
                      "https://ubuntu.com/server", "Canonical"),
    "kubuntu": ("Kubuntu", "Ubuntu with the KDE Plasma desktop; live session and installer",
                "https://kubuntu.org/", "Kubuntu"),
    "xubuntu": ("Xubuntu", "Ubuntu with the light, classic Xfce desktop",
                "https://xubuntu.org/", "Xubuntu"),
    "lubuntu": ("Lubuntu", "Ubuntu with the lightweight LXQt desktop",
                "https://lubuntu.me/", "Lubuntu"),
    "ubuntu-mate": ("Ubuntu MATE", "Ubuntu with the traditional MATE desktop; live session and installer",
                    "https://ubuntu-mate.org/", "Ubuntu MATE"),
    "ubuntu-budgie": ("Ubuntu Budgie", "Ubuntu with the simple, modern Budgie desktop; live session and installer",
                      "https://ubuntubudgie.org/", "Ubuntu Budgie"),
    "ubuntustudio": ("Ubuntu Studio", "Ubuntu set up for audio, video and graphics production, with KDE Plasma",
                     "https://ubuntustudio.org/", "Ubuntu Studio"),
    "ubuntucinnamon": ("Ubuntu Cinnamon", "Ubuntu with the Cinnamon desktop; live session and installer",
                       "https://ubuntucinnamon.org/", "Ubuntu Cinnamon"),
    "ubuntu-unity": ("Ubuntu Unity", "Ubuntu with the classic Unity desktop; live session and installer",
                     "https://ubuntuunity.org/", "Ubuntu Unity"),
    "edubuntu": ("Edubuntu", "Ubuntu for schools and home learning, with educational software included",
                 "https://www.edubuntu.org/", "Edubuntu"),
    "ubuntukylin": ("Ubuntu Kylin", "Ubuntu for Chinese-language users, with the UKUI desktop",
                    "https://www.ubuntukylin.com/", "Ubuntu Kylin"),
    "debian-netinst": ("Debian netinst", "Small Debian installer; fetches packages over the network",
                       "https://www.debian.org/distrib/netinst", "Debian Project"),
    "debian-dvd": ("Debian DVD", "Debian installer with a large package set on the disc; installs offline",
                   "https://www.debian.org/CD/", "Debian Project"),
    "linuxmint-cinnamon": ("Linux Mint Cinnamon", "Friendly, traditional desktop that is easy for newcomers from Windows",
                           "https://linuxmint.com/", "Linux Mint"),
    "linuxmint-mate": ("Linux Mint MATE", "Linux Mint with the classic, stable MATE desktop",
                       "https://linuxmint.com/", "Linux Mint"),
    "linuxmint-xfce": ("Linux Mint Xfce", "Linux Mint with the light Xfce desktop, for older or slower PCs",
                       "https://linuxmint.com/", "Linux Mint"),
    "linuxmint-kde": ("Linux Mint KDE", "Linux Mint with the KDE Plasma desktop; discontinued after Mint 18.3",
                      "https://linuxmint.com/", "Linux Mint"),
    "alpine-standard": ("Alpine Standard", "Tiny security-oriented musl/BusyBox Linux; boots to a shell, runs from RAM",
                        "https://alpinelinux.org/", "Alpine Linux"),
    "alpine-extended": ("Alpine Extended", "Alpine with extra packages on the image, for routers and offline setups",
                        "https://alpinelinux.org/", "Alpine Linux"),
    "alpine-virt": ("Alpine Virtual", "Alpine with a slimmed-down kernel for virtual machines",
                    "https://alpinelinux.org/", "Alpine Linux"),
}

DEBIAN_DESKTOPS = {
    "gnome": ("GNOME", "linux"), "kde": ("KDE", "linux"), "cinnamon": ("Cinnamon", "linux"),
    "mate": ("MATE", "linux"), "xfce": ("Xfce", "lightweight"), "lxde": ("LXDE", "lightweight"),
    "lxqt": ("LXQt", "lightweight"), "standard": ("Standard", "linux"),
}
for _key, (_label, _category) in DEBIAN_DESKTOPS.items():
    _what = "without a desktop; a live command line" if _key == "standard" else f"with {_label}"
    META[f"debian-live-{_key}"] = (
        f"Debian Live {_label}", f"Stable Debian {_what}; try it live or install it",
        "https://www.debian.org/CD/live/", "Debian Project")

for _distro, _home, _publisher in (
        ("Rocky", "https://rockylinux.org/", "Rocky Enterprise Software Foundation"),
        ("AlmaLinux", "https://almalinux.org/", "AlmaLinux OS Foundation")):
    _family = {"Rocky": "rocky", "AlmaLinux": "almalinux"}[_distro]
    _label = {"Rocky": "Rocky Linux"}.get(_distro, _distro)
    META[f"{_family}-minimal"] = (
        f"{_label} Minimal", "RHEL-compatible enterprise server; minimal offline installer", _home, _publisher)
    META[f"{_family}-boot"] = (
        f"{_label} Boot", "RHEL-compatible enterprise server; small installer that needs a network", _home, _publisher)
    META[f"{_family}-dvd"] = (
        f"{_label} DVD", "RHEL-compatible enterprise server; full offline installer, very large", _home, _publisher)

FEDORA_HOME = "https://fedoraproject.org/"
FEDORA_NAMES = {   # edition key -> (display name, description)
    "Workstation": ("Fedora Workstation", "Cutting-edge GNOME desktop for developers; live session and installer"),
    "KDE": ("Fedora KDE Plasma", "Fedora with the KDE Plasma desktop; live session and installer"),
    "Server-dvd": ("Fedora Server DVD", "Offline installer for Fedora Server"),
    "Server-netinst": ("Fedora Server netinst", "Network installer for Fedora Server and other Fedora package sets"),
    "Everything-netinst": ("Fedora Everything", "Network installer that can install any Fedora edition or package set"),
    "Silverblue": ("Fedora Silverblue", "Image-based Fedora with GNOME; atomic updates and rollback"),
    "Kinoite": ("Fedora Kinoite", "Image-based Fedora with KDE Plasma; atomic updates and rollback"),
    "Sway-Atomic": ("Fedora Sway Atomic", "Image-based Fedora with the Sway tiling compositor; atomic updates"),
    "Budgie-Atomic": ("Fedora Budgie Atomic", "Image-based Fedora with the Budgie desktop; atomic updates"),
    "COSMIC-Atomic": ("Fedora COSMIC Atomic", "Image-based Fedora with the COSMIC desktop; atomic updates"),
    "Security": ("Fedora Security Lab", "Fedora with security auditing, forensics and rescue tools; live image"),
    "Games": ("Fedora Games", "Fedora live image with a large collection of free games"),
    "Astronomy_KDE": ("Fedora Astronomy", "Fedora with astronomy and astrophotography software on KDE Plasma"),
    "Design_suite": ("Fedora Design Suite", "Fedora with free tools for graphic design and illustration"),
    "Jam_KDE": ("Fedora Jam", "Fedora for musicians and audio production, on KDE Plasma"),
    "Python_Classroom": ("Fedora Python Classroom", "Fedora set up for teaching and learning Python"),
    "Robotics": ("Fedora Robotics", "Fedora with free robotics software and simulators"),
    "Scientific_KDE": ("Fedora Scientific", "Fedora with numerical and scientific software on KDE Plasma"),
    "Comp_Neuro": ("Fedora Comp Neuro", "Fedora with free software for computational neuroscience"),
    "SoaS": ("Fedora Sugar on a Stick", "Fedora with the Sugar learning environment for children"),
}
FEDORA_ALIASES = {"Sericea": "Sway-Atomic", "Onyx": "Budgie-Atomic", "KDE-Desktop": "KDE",
                  "SwayAtomic": "Sway-Atomic", "BudgieAtomic": "Budgie-Atomic",
                  "CosmicAtomic": "COSMIC-Atomic",
                  "Scientific": "Scientific_KDE", "Astronomy": "Astronomy_KDE", "Jam": "Jam_KDE"}
FEDORA_FAMILIES = {"Security": "fedora-security-lab"}
FEDORA_ORDER = ["Workstation", "KDE", "Silverblue", "Kinoite", "Server-dvd", "Server-netinst",
                "Everything-netinst"]


def fedora_meta(key):
    if key in FEDORA_NAMES:
        name, description = FEDORA_NAMES[key]
    else:
        label = key.replace("-", " ").replace("_", " ")
        name = f"Fedora {label}"
        description = f"Fedora with the {label} desktop; live session and installer"
    return name, description, FEDORA_HOME, "Fedora Project"


# --------------------------------------------------------------------------
# Resolvers

UBUNTU_FLAVOURS = [   # (file prefix and base family, cdimage directory, category)
    ("kubuntu", "kubuntu", "linux"),
    ("ubuntu-mate", "ubuntu-mate", "linux"),
    ("ubuntu-budgie", "ubuntu-budgie", "linux"),
    ("ubuntucinnamon", "ubuntucinnamon", "linux"),
    ("ubuntu-unity", "ubuntu-unity", "linux"),
    ("ubuntustudio", "ubuntustudio", "linux"),
    ("edubuntu", "edubuntu", "linux"),
    ("ubuntukylin", "ubuntukylin", "linux"),
    ("xubuntu", "xubuntu", "lightweight"),
    ("lubuntu", "lubuntu", "lightweight"),
]


def _ubuntu_is_lts(series):
    return series[1] == 4 and series[0] % 2 == 0


def _ubuntu_tree(root, subdir, editions, flavour):
    """Walk an Ubuntu release tree.

    editions is a list of (base family, category, order, filename regex);
    each regex has groups for the version and the architecture.
    """
    series_dirs = {}
    for name in listing(root):
        if re.fullmatch(r"\d\d\.\d\d(\.\d+)*/", name):
            key = version_key(name)
            series_dirs.setdefault(key[:2], []).append((key, name))
    if not series_dirs:
        raise SourceError(f"no releases listed at {root}")
    all_series = sorted(series_dirs, reverse=True)
    wanted = [s for s in all_series if _ubuntu_is_lts(s)][:MAJORS_KEPT + 2]
    if all_series[0] not in wanted:
        wanted.insert(0, all_series[0])
    main_eol = eol_dates("ubuntu")

    found = []
    for series in wanted:
        cycle = "%02d.%02d" % series
        lts = _ubuntu_is_lts(series)
        if flavour:   # flavours are supported for three years (LTS) or nine months
            year, month = 2000 + series[0], series[1]
            eol = (datetime.date(year + 3, month, 30) if lts
                   else datetime.date(year + (month + 9 - 1) // 12, (month + 9 - 1) % 12 + 1, 28))
        else:
            eol = main_eol.get(cycle)
        for _key, name in sorted(series_dirs[series], reverse=True)[:4]:
            base_url = f"{root}{name}{subdir}"
            sums, _sizes = checksums(base_url + "SHA256SUMS")
            hits, ranks = {}, {}
            for filename, sha in sorted(sums.items()):
                for base, category, order, pattern in editions:
                    match = re.fullmatch(pattern, filename)
                    if not match:
                        continue
                    slot = (base, match.group(2))
                    version = match.group(1)
                    # A directory can still list an older point release;
                    # take the newest, and the live server installer where
                    # both kinds exist.
                    rank = (version_key(version), "live" in filename)
                    if slot in ranks and rank < ranks[slot]:
                        continue
                    ranks[slot] = rank
                    hits[slot] = candidate(
                        base, ARCHES[match.group(2)], category, order, cycle,
                        f"{version} LTS" if lts else version,
                        base_url + filename, sha, major=lts, eol=eol)
            if hits:
                found.extend(hits.values())
                break
    return found


def ubuntu():
    arch = r"(amd64|arm64)"
    main = [
        ("ubuntu-desktop", "linux", 0, rf"ubuntu-([\d.]+)-desktop-{arch}\.iso"),
        ("ubuntu-server", "server", 0, rf"ubuntu-([\d.]+)-(?:live-)?server-{arch}\.iso"),
    ]
    found = _ubuntu_tree("https://releases.ubuntu.com/", "", main, False)
    found += _ubuntu_tree("https://cdimage.ubuntu.com/releases/", "release/", main, False)
    for order, (prefix, directory, category) in enumerate(UBUNTU_FLAVOURS, 1):
        edition = [(prefix, category, order,
                    rf"{re.escape(prefix)}-([\d.]+)-(?:desktop|dvd)-{arch}\.iso")]
        found += _ubuntu_tree(f"https://cdimage.ubuntu.com/{directory}/releases/",
                              "release/", edition, True)
    return found


def debian():
    newest = {}   # major -> (version key, version, root)
    for root in ("https://cdimage.debian.org/debian-cd/",
                 "https://cdimage.debian.org/cdimage/archive/"):
        for name in listing(root):
            match = re.fullmatch(r"(\d+\.\d+\.\d+)/", name)
            if match:
                key = version_key(name)
                if key[0] not in newest or key > newest[key[0]][0]:
                    newest[key[0]] = (key, match.group(1), root)
    if not newest:
        raise SourceError("no Debian releases listed")
    eol = eol_dates("debian")
    found = []
    for major in sorted(newest, reverse=True)[:MAJORS_KEPT]:
        _key, version, root = newest[major]
        cycle = str(major)
        for deb_arch in ("amd64", "arm64"):
            for directory, suffix, base in (("iso-cd", "netinst", "debian-netinst"),
                                            ("iso-dvd", "DVD-1", "debian-dvd")):
                url = f"{root}{version}/{deb_arch}/{directory}/"
                sums, _sizes = checksums(url + "SHA256SUMS")
                filename = f"debian-{version}-{deb_arch}-{suffix}.iso"
                if filename in sums:
                    found.append(candidate(base, ARCHES[deb_arch], "server",
                                           0 if suffix == "netinst" else 1, cycle, version,
                                           url + filename, sums[filename], eol=eol.get(cycle)))
            url = f"{root}{version}-live/{deb_arch}/iso-hybrid/"
            sums, _sizes = checksums(url + "SHA256SUMS")
            for order, (desktop, (_label, category)) in enumerate(DEBIAN_DESKTOPS.items()):
                filename = f"debian-live-{version}-{deb_arch}-{desktop}.iso"
                if filename in sums:
                    found.append(candidate(f"debian-live-{desktop}", ARCHES[deb_arch], category,
                                           order, cycle, version, url + filename, sums[filename],
                                           eol=eol.get(cycle)))
    return found


def _fedora_key(filename):
    name = filename[:-len(".iso")]
    name = re.sub(r"[-.](x86_64|aarch64)", "", name)
    name = re.sub(r"-\d+-\d+(\.\d+)*$", "", name)
    name = re.sub(r"^Fedora-", "", name)
    name = re.sub(r"-(Live|ostree|Installer)\b", "", name)
    return FEDORA_ALIASES.get(name, name)


def fedora():
    current = "https://dl.fedoraproject.org/pub/fedora/linux/releases/"
    archive = "https://archives.fedoraproject.org/pub/archive/fedora/linux/releases/"
    download = "https://download.fedoraproject.org/pub/fedora/linux/releases/"
    numbers = sorted((int(n[:-1]) for n in listing(current) if re.fullmatch(r"\d+/", n)),
                     reverse=True)
    if not numbers:
        raise SourceError("no Fedora releases listed")
    eol = eol_dates("fedora")
    found = []
    for number in numbers[:MAJORS_KEPT]:
        variants = listing(f"{current}{number}/")
        root, url_root = current, download
        if "Everything/" not in variants:
            variants = listing(f"{archive}{number}/")
            root = url_root = archive
        for variant in variants:
            if not variant.endswith("/") or variant in ("Cloud/", "Container/", "IoT/"):
                continue
            for arch in ("x86_64", "aarch64"):
                path = f"{number}/{variant}{arch}/iso/"
                seen = set()
                for name in listing(root + path):
                    if not name.endswith("CHECKSUM"):
                        continue
                    sums, sizes = checksums(root + path + name)
                    for filename, sha in sorted(sums.items()):
                        if not filename.endswith(".iso") or "-osb-" in filename:
                            continue
                        key = _fedora_key(filename)
                        if key in seen:
                            continue
                        seen.add(key)
                        base = FEDORA_FAMILIES.get(key, "fedora-" + key.lower().replace("_", "-"))
                        META.setdefault(base, fedora_meta(key))
                        if key.startswith(("Server", "Everything")):
                            category = "server"
                        else:
                            category = {"Security": "security", "Games": "gaming"}.get(key, "linux")
                        order = FEDORA_ORDER.index(key) if key in FEDORA_ORDER else len(FEDORA_ORDER)
                        found.append(candidate(
                            base, arch, category, (order, key), str(number), str(number),
                            url_root + path + filename, sha, size=sizes.get(filename),
                            eol=eol.get(str(number))))
    return found


def _enterprise(family, prefix, list_root, url_root, product):
    newest = {}
    for name in listing(list_root):
        if re.fullmatch(r"\d+\.\d+/", name):
            key = version_key(name)
            if key[0] not in newest or key > newest[key[0]][0]:
                newest[key[0]] = (key, name[:-1])
    if not newest:
        raise SourceError(f"no releases listed at {list_root}")
    eol = eol_dates(product)
    found = []
    for major in sorted(newest, reverse=True)[:MAJORS_KEPT]:
        version = newest[major][1]
        for arch in ("x86_64", "aarch64"):
            path = f"{version}/isos/{arch}/"
            sums, sizes = checksums(list_root + path + "CHECKSUM")
            for order, kind in enumerate(("minimal", "boot", "dvd")):
                for filename in (f"{prefix}-{version}-{arch}-{kind}.iso",
                                 f"{prefix}-{version}-{arch}-{kind}1.iso"):
                    if filename in sums:
                        found.append(candidate(
                            f"{family}-{kind}", arch, "server", order, str(major), version,
                            url_root + path + filename, sums[filename],
                            size=sizes.get(filename), eol=eol.get(str(major))))
                        break
    return found


def rocky():
    return _enterprise("rocky", "Rocky", "https://dl.rockylinux.org/pub/rocky/",
                       "https://download.rockylinux.org/pub/rocky/", "rocky-linux")


def almalinux():
    root = "https://repo.almalinux.org/almalinux/"
    return _enterprise("almalinux", "AlmaLinux", root, root, "almalinux")


def linuxmint():
    root = "https://mirrors.edge.kernel.org/linuxmint/stable/"
    newest = {}
    for name in listing(root):
        if re.fullmatch(r"\d+(\.\d+)?/", name):
            key = version_key(name)
            if key[0] not in newest or key > newest[key[0]][0]:
                newest[key[0]] = (key, name[:-1])
    if not newest:
        raise SourceError("no Linux Mint releases listed")
    eol = eol_dates("linuxmint")
    found = []
    for major in sorted(newest, reverse=True)[:MAJORS_KEPT]:
        version = newest[major][1]
        sums, _sizes = checksums(f"{root}{version}/sha256sum.txt")
        for order, (desktop, category) in enumerate((("cinnamon", "linux"), ("mate", "linux"),
                                                     ("kde", "linux"), ("xfce", "lightweight"))):
            filename = f"linuxmint-{version}-{desktop}-64bit.iso"
            if filename in sums:
                found.append(candidate(f"linuxmint-{desktop}", "x86_64", category, order,
                                       str(major), version, f"{root}{version}/{filename}",
                                       sums[filename], eol=eol.get(version)))
    return found


def alpine():
    root = "https://dl-cdn.alpinelinux.org/alpine/"
    branches = sorted((n[:-1] for n in listing(root) if re.fullmatch(r"v\d+\.\d+/", n)),
                      key=version_key, reverse=True)
    if not branches:
        raise SourceError("no Alpine branches listed")
    eol = eol_dates("alpine-linux")
    flavours = {"alpine-standard": ("lightweight", 0), "alpine-extended": ("lightweight", 1),
                "alpine-virt": ("server", 2)}
    found = []
    for branch in branches[:MAJORS_KEPT + 1]:
        cycle = branch[1:]
        for arch in ("x86_64", "aarch64"):
            url = f"{root}{branch}/releases/{arch}/"
            text = fetch(url + "latest-releases.yaml") or ""
            for block in re.split(r"(?m)^-\s*$", text):
                fields = dict(re.findall(r"(?m)^\s+(\w+):\s*(\S+)\s*$", block))
                flavour = fields.get("flavor")
                filename = fields.get("iso", "")
                if flavour in flavours and filename.endswith(".iso") and "sha256" in fields:
                    category, order = flavours[flavour]
                    found.append(candidate(
                        flavour, arch, category, order, cycle, fields.get("version", cycle),
                        url + filename, fields["sha256"],
                        size=int(fields["size"]) if fields.get("size", "").isdigit() else None,
                        eol=eol.get(cycle)))
    return found


GROUPS = {   # group name shown in the app -> resolver
    "Ubuntu": ubuntu,
    "Debian": debian,
    "Fedora": fedora,
    "Linux Mint": linuxmint,
    "Rocky Linux": rocky,
    "AlmaLinux": almalinux,
    "Alpine Linux": alpine,
}


# --------------------------------------------------------------------------
# Building entries

def select(candidates):
    """Keep the newest release and the newest majors of every family."""
    families = {}
    for item in candidates:
        families.setdefault((item["base"], item["arch"]), {}).setdefault(item["cycle"], item)
    kept = []
    for members in families.values():
        ordered = sorted(members.values(), key=lambda c: version_key(c["cycle"]), reverse=True)
        majors = [c for c in ordered if c["major"]][:MAJORS_KEPT]
        kept.extend(([] if ordered[0] in majors else [ordered[0]]) + majors)
    return kept


def measure(item):
    """Fill in the size and boot mode of a candidate.

    Returns None, or a problem with this one image. A server that cannot be
    reached at all raises SourceError, so that a network failure never
    shrinks a distribution's list.
    """
    error = None
    for attempt in range(4):
        try:
            if item["size"] is None:
                with check_catalog._open(item["url"], TIMEOUT, method="HEAD") as response:
                    length = response.headers.get("Content-Length", "")
                if not length.isdigit():
                    return "server sent no Content-Length"
                item["size"] = int(length)
            sector = check_catalog._first_sector(item["url"], None, TIMEOUT)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return "HTTP 404"
            error = exc   # a redirector can land on a mirror that refuses
        except (urllib.error.URLError, OSError) as exc:
            error = exc
        time.sleep(3 * (attempt + 1))
    else:
        raise SourceError(f"cannot read {item['url']}: {error}")
    if len(sector) < 512:
        return "image is shorter than one sector"
    item["mode"] = "disk" if sector[510:512] == b"\x55\xaa" else "cdrom"
    return None


# Descriptions written by describe(); these are rewritten on every run.
GENERATED_PREFIXES = ("Earlier release;", "End of life since ")


def describe(item, base_description, newest, today):
    if newest:
        return base_description
    if item["eol"] is None:
        return "Earlier release; see the publisher's site for its support status"
    when = item["eol"].strftime("%B %Y")
    if item["eol"] >= today:
        return f"Earlier release; security updates until {when}"
    return f"End of life since {when}, no security updates; for old hardware and testing"


def build(group, candidates, existing, jobs, log):
    """Turn a group's candidates into catalog entries, in display order."""
    chosen = select(candidates)
    with concurrent.futures.ThreadPoolExecutor(max(1, jobs)) as pool:
        problems = list(pool.map(measure, chosen))
    usable = []
    for item, problem in zip(chosen, problems):
        if problem:
            log(f"  skipped {item['url']}: {problem}")
        else:
            usable.append(item)

    heads = {}   # family or lone id -> newest existing entry
    for entry in existing:
        heads.setdefault(entry.get("family") or entry["id"], entry)
    old_descriptions = {}
    for entry in existing:
        if entry.get("family"):
            old_descriptions.setdefault(entry["family"], []).append(entry)

    today = datetime.date.today()
    usable.sort(key=lambda c: (c["order"] if isinstance(c["order"], tuple) else (c["order"], ""),
                               c["base"], c["arch"] != "x86_64",
                               [-part for part in version_key(c["cycle"])]))
    entries, newest_seen = [], set()
    for item in usable:
        family = item["base"] + ("" if item["arch"] == "x86_64" else "-arm64")
        head = heads.get(family) or heads.get(item["base"])
        if head:
            name, description = head["name"], head["description"]
            homepage, publisher = head["homepage"], head.get("publisher", "")
            if item["base"] in META:
                description = META[item["base"]][1]
        elif item["base"] in META:
            name, description, homepage, publisher = META[item["base"]]
        else:
            log(f"  skipped {item['url']}: no name or description for {item['base']}")
            continue
        if len(name) > check_catalog.NAME_MAX:
            log(f"  skipped {item['url']}: name '{name}' is too long")
            continue
        newest = family not in newest_seen
        newest_seen.add(family)
        text = None
        for old in old_descriptions.get(family, []):   # keep hand-written text
            rest = old["version"][len(item["cycle"]):]
            if (old["version"].startswith(item["cycle"]) and not rest[:1].isdigit()
                    and not old["description"].startswith(GENERATED_PREFIXES)):
                text = old["description"]
        if text is None:
            text = describe(item, description, newest, today)
        entry = {
            "id": f"{family}-{re.sub(r'[^a-z0-9]+', '-', item['cycle'].lower()).strip('-')}",
            "family": family,
            "group": group,
            "name": name,
            "version": item["version"],
            "category": item["category"],
            "arch": item["arch"],
            "description": text[:check_catalog.DESCRIPTION_MAX],
            "homepage": homepage,
            "publisher": publisher,
            "url": item["url"],
            "filename": item["url"].rsplit("/", 1)[1],
            "size": item["size"],
            "sha256": item["sha256"],
            "compression": None,
            "mode": item["mode"],
        }
        if not publisher:
            del entry["publisher"]
        entries.append(entry)
    return entries


def merge(images, group, entries):
    """Replace a group's entries in the image list, keeping its position."""
    families = {entry["family"] for entry in entries}
    bases = {re.sub(r"-arm64$", "", family) for family in families}

    def claimed(entry):
        return (entry.get("group") == group or entry.get("family") in families
                or (not entry.get("family") and entry["id"] in bases))

    blocks = {}
    for entry in entries:
        blocks.setdefault(entry["category"], []).append(entry)
    merged = []
    for entry in images:
        if not claimed(entry):
            merged.append(entry)
        elif entry["category"] in blocks:
            merged.extend(blocks.pop(entry["category"]))
    for category, block in blocks.items():
        position = max((i + 1 for i, e in enumerate(merged) if e["category"] == category),
                       default=len(merged))
        merged[position:position] = block
    return merged


def main(argv=None):
    global TIMEOUT
    parser = argparse.ArgumentParser(description="Regenerate multi-version catalog entries.")
    parser.add_argument("catalog", nargs="?", default=check_catalog.DEFAULT_CATALOG)
    parser.add_argument("--only", help="comma-separated group names to update (default: all)")
    parser.add_argument("--jobs", type=int, default=8, help="parallel connections (default: 8)")
    parser.add_argument("--timeout", type=float, default=TIMEOUT)
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing")
    args = parser.parse_args(argv)
    TIMEOUT = args.timeout

    with open(args.catalog, encoding="utf-8") as handle:
        catalog = json.load(handle)
    wanted = None
    if args.only:
        wanted = {name.strip().lower() for name in args.only.split(",")}
        unknown = wanted - {name.lower() for name in GROUPS}
        if unknown:
            parser.error("unknown group: " + ", ".join(sorted(unknown)))

    def log(message):
        print(message, flush=True)

    images = catalog["images"]
    before = json.dumps(images, sort_keys=True)
    failed = False
    for group, resolver in GROUPS.items():
        if wanted is not None and group.lower() not in wanted:
            continue
        log(f"{group}:")
        try:
            entries = build(group, resolver(), images, args.jobs, log)
        except SourceError as exc:
            log(f"  left unchanged: {exc}")
            failed = True
            continue
        if not entries:
            log("  left unchanged: nothing found")
            failed = True
            continue
        images = merge(images, group, entries)
        families = {entry["family"] for entry in entries}
        log(f"  {len(entries)} images in {len(families)} editions")

    if json.dumps(images, sort_keys=True) != before:
        catalog["images"] = images
        catalog["updated"] = datetime.date.today().isoformat()
        errors = check_catalog.validate(catalog)
        for error in errors:
            log(f"FAIL  {error}")
        if errors:
            return 1
        if not args.dry_run:
            with open(args.catalog, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n")
        log(f"{'would write' if args.dry_run else 'wrote'} {len(images)} images")
    else:
        log("no changes")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
