#!/usr/bin/env python3
"""Resolve a sketch's #include lines into Arduino Library Manager installs.

Why this exists
---------------
The server lane compiles ESP32 sketches through ``espidf_compiler.py``, which
resolves every include against an on-disk library pool
(``_find_library_for_header``) before building, so a sketch that says
``#include <DHT.h>`` without declaring the library still compiles. The Actions
lane used to install only what the request declared in ``libraries``, so the
identical sketch died with::

    powerx-sketch.ino:98:1: error: 'DHT' does not name a type

That is the difference between "works on the server" and "fails when an admin
picks GitHub Actions". This script closes it the same way the server does: scan
includes, find the library that really ships each unresolved header, and install
it by its canonical name.

Mechanism (verified against arduino-cli 1.0.4)
----------------------------------------------
* Candidates come from ``arduino-cli lib search <stem> --json``. Each entry
  carries ``releases[version].resources.url`` and
  ``releases[version].dependencies``.
* There is **no** header index anywhere in this chain: the public
  ``library_index.json`` has no ``headerfiles`` field, the JSON search output has
  no ``includes`` field, and ``lib search includes:DHT.h`` returns nothing. So a
  candidate is confirmed by downloading its release archive and listing the file
  names — cheap (tens of KB), authoritative, and it stops a same-named file in an
  unrelated package from winning (<Servo.h> has six such providers in the live
  cache).
* Ranking mirrors ``_find_library_for_header``: normalized name == header stem
  beats an esp32-declared architecture, which beats a substring match, with
  alphabetical as a deterministic tie-break.
* ``dependencies`` is followed transitively from the index, because "DHT sensor
  library" silently needs "Adafruit Unified Sensor" to link.
* Ambiguity yields **no** install rather than a plausible-but-wrong one, and any
  failure degrades to installing nothing extra, leaving the build exactly as
  good as it was before.

Usage
-----
    python3 scripts/esp32_libs.py --sketch-dir /tmp/powerx-sketch \
        --core-dir "$HOME/.arduino15/packages/esp32/hardware/esp32" \
        --declared /tmp/powerx-libraries.json --install

Prints a JSON array of canonical names on stdout, writes it to ``--out`` when
given, and appends ``install=<json>`` to ``$GITHUB_OUTPUT`` when set.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import urllib.request
import zipfile

INCLUDE_RE = re.compile(r'^\s*#\s*include\s*(?:<([^>]+)>|"([^"]+)")', re.MULTILINE)

# PowerX generates these itself; they ship in the sketch dir, not the Manager.
GENERATED_HEADERS = {"powerx_sensors.h", "velxio_compat.h"}

STANDARD_CXX = {
    "algorithm", "array", "atomic", "bit", "bitset", "cassert", "cctype",
    "cerrno", "cfenv", "cfloat", "chrono", "cinttypes", "climits", "clocale",
    "cmath", "codecvt", "compare", "complex", "condition_variable", "csetjmp",
    "csignal", "cstdarg", "cstddef", "cstdint", "cstdio", "cstdlib", "cstring",
    "ctime", "cuchar", "cwchar", "cwctype", "deque", "exception", "filesystem",
    "forward_list", "fstream", "functional", "future", "initializer_list",
    "iomanip", "ios", "iosfwd", "iostream", "istream", "iterator", "limits",
    "list", "locale", "map", "memory", "mutex", "new", "numbers", "numeric",
    "optional", "ostream", "queue", "random", "ranges", "ratio", "regex",
    "set", "shared_mutex", "span", "sstream", "stack", "stdexcept",
    "streambuf", "string", "string_view", "system_error", "thread", "tuple",
    "type_traits", "typeindex", "typeinfo", "unordered_map", "unordered_set",
    "utility", "valarray", "variant", "vector",
}
STANDARD_C = {
    "assert.h", "complex.h", "ctype.h", "dirent.h", "errno.h", "fcntl.h",
    "fenv.h", "float.h", "inttypes.h", "iso646.h", "limits.h", "locale.h",
    "math.h", "setjmp.h", "signal.h", "stdarg.h", "stdbool.h", "stddef.h",
    "stdint.h", "stdio.h", "stdlib.h", "string.h", "strings.h", "tgmath.h",
    "time.h", "unistd.h", "wchar.h", "wctype.h", "malloc.h", "endian.h",
    "getopt.h", "termios.h", "poll.h", "ifaddrs.h",
}
SYSTEM_DIR_PREFIXES = ("std/", "bits/", "ext/", "sys/", "asm/", "linux/",
                       "machine/", "arpa/", "netinet/", "net/", "pthread/",
                       "sched/", "X11/", "GL/", "GLES", "VK/", "EGL/")

MAX_VERIFY_BYTES = 8 * 1024 * 1024
# Bound the work per header so a common word like "Timer.h" cannot stall a build.
MAX_CANDIDATES_PER_HEADER = 12


def norm(name: str) -> str:
    """Normalized comparison key, matching espidf_compiler._norm_lib_name."""
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _cli(args: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(["arduino-cli", *args], capture_output=True,
                          text=True, timeout=timeout, check=False)


# ── Source scanning ───────────────────────────────────────────────────────────

def find_includes(sketch_dir: pathlib.Path) -> set[str]:
    headers: set[str] = set()
    for path in sketch_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in (".ino", ".c", ".cpp", ".cc", ".cxx",
                                       ".h", ".hpp"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        text = re.sub(r"//[^\n]*", "", text)
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
        for match in INCLUDE_RE.finditer(text):
            name = (match.group(1) or match.group(2)).strip()
            if name:
                headers.add(name)
    return headers


def local_headers(sketch_dir: pathlib.Path) -> set[str]:
    found = {p.name for ext in ("*.h", "*.hpp", "*.ino")
             for p in sketch_dir.rglob(ext)}
    return found | GENERATED_HEADERS


def core_headers(core_dir: pathlib.Path | None) -> set[str]:
    """Headers the installed ESP32 core already provides (Arduino + IDF layout)."""
    headers: set[str] = set()
    if core_dir is None or not _readable_dir(core_dir):
        return headers
    for version in sorted(core_dir.iterdir()):
        for sub in ("libraries", "cores", "tools", "idf"):
            root = version / sub
            if _readable_dir(root):
                headers |= {p.name for p in root.rglob("*.h")}
                headers |= {p.name for p in root.rglob("*.hpp")}
    return headers


# Headers arduino-esp32 always provides, whatever version is installed. The
# workflow normally discovers these from the core tree via --core-dir, but that
# directory is absent before `core install` runs and on any runner where the
# layout differs. Hardcoding the common set keeps the resolver from installing a
# look-alike library over a core header — which would shadow Arduino's own WiFi
# or Wire and break a build that was otherwise fine.
CORE_ALWAYS_PROVIDED = {
    "arduino.h", "wiring.h", "wiring_private.h", "esp32-hal.h", "soc/soc.h",
    "wifi.h", "wifiap.h", "wifistation.h", "wifiudp.h", "wificlient.h",
    "wifiserver.h", "wifiprotocol.h", "network.h", "networkclient.h",
    "networkserver.h", "networkudp.h", "wire.h", "spi.h", "sdmmc_mmc.h",
    "fs.h", "ffat.h", "littlefs.h", "spiffs.h", "preferences.h", "eeprom.h",
    "ticker.h", "rtos.h", "freertos_stats.h", "bledevice.h", "ble29enum.h",
    "bluetoothserial.h", "updaserial.h", "serialusb.h", "usb.h", "keyboard.h",
    "mouse.h", "hal.h", "espnow.h", "esp_wifi.h", "driver/gpio.h",
}

# Libraries that are pure aliases of a core header and must never be chosen.
NAME_STOPWORDS = {"wifi", "wire", "spi", "fs", "network", "ble", "string"}


def _core_alias(header: str, name: str) -> bool:
    """True when a candidate is just the core header renamed as a package."""
    stem = norm(re.sub(r"\.(h|hpp)$", "", header, flags=re.IGNORECASE))
    return norm(name) == stem and stem in NAME_STOPWORDS


def is_system(header: str) -> bool:
    low = header.lower()
    if low in CORE_ALWAYS_PROVIDED or f"{low}/" in header.lower():
        return True
    if any(low.startswith(f"{p}/") for p in ("driver/", "esp_", "nvs", "freertos",
                                             "soc/", "hal/", "rom/", "xtensa/")):
        return True
    if header in STANDARD_CXX or header in STANDARD_C:
        return True
    if header.startswith(SYSTEM_DIR_PREFIXES):
        return True
    # Bare words with no extension are core/POSIX names, never Arduino libs.
    return "." not in header and "/" not in header


# ── Index queries ─────────────────────────────────────────────────────────────

def _readable_dir(path: pathlib.Path) -> bool:
    """True when `path` is a directory we can actually list.

    A plain `.is_dir()` returns True for /root/Arduino/libraries on a machine
    where that tree belongs to another user, and the following iterdir() then
    raises PermissionError. That used to abort the whole resolution; an
    unreadable candidate directory is simply not usable.
    """
    try:
        return path.is_dir() and os.access(path, os.R_OK | os.X_OK)
    except OSError:
        return False


def _installed_dirs() -> list[pathlib.Path]:
    """Sketchbook / data directories holding user-installed libraries."""
    roots: list[pathlib.Path] = []
    for env_key in ("ARDUINO_SKETCHBOOK", "ARDUINO_DIRECTORIES_USER"):
        val = os.environ.get(env_key, "").strip()
        if val:
            roots.append(pathlib.Path(val))
    data = os.environ.get("ARDUINO_DIRECTORIES_DATA", "").strip()
    if data:
        roots.append(pathlib.Path(data) / "libraries")
    home = pathlib.Path.home()
    roots += [home / "Arduino" / "libraries", home / ".arduino15" / "libraries",
              pathlib.Path("/root/Arduino/libraries")]
    return [r for r in roots if _readable_dir(r)]


_PROPS_CACHE: dict[pathlib.Path, dict] = {}


def _props(lib_dir: pathlib.Path) -> dict[str, str]:
    """Parse library.properties (cached): name, architectures, depends."""
    cached = _PROPS_CACHE.get(lib_dir)
    if cached is not None:
        return cached
    props: dict[str, str] = {}
    path = lib_dir / "library.properties"
    if path.is_file():
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    key, _, value = line.partition("=")
                    props[key.strip().lower()] = value.strip()
        except OSError:
            pass
    _PROPS_CACHE[lib_dir] = props
    return props


def installed_providers() -> dict[str, str]:
    """Map normalized header name -> canonical library name for installed libs.

    Lets a second run resolve "DHT.h" from disk in milliseconds instead of
    re-querying the index and re-downloading archives, and it prefers a library
    the user already has over fetching a new one.
    """
    mapping: dict[str, str] = {}
    for root in _installed_dirs():
        for lib_dir in sorted(root.iterdir()):
            if not lib_dir.is_dir():
                continue
            props = _props(lib_dir)
            display = props.get("name") or lib_dir.name
            for base in (lib_dir, lib_dir / "src"):
                if not base.is_dir():
                    continue
                for header in list(base.glob("*.h")) + list(base.glob("*.hpp")):
                    mapping.setdefault(norm(header.name), display)
    return mapping


def _search(term: str) -> list[dict]:
    """Index entries matching `term`, newest-shape first."""
    proc = _cli(["lib", "search", term, "--json"])
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return []
    out: list[dict] = []
    for lib in data.get("libraries") or []:
        name = lib.get("name") or ""
        releases = lib.get("releases") or {}
        version = (lib.get("latest") or {}).get("version")
        release = releases.get(version) or {}
        url = (release.get("resources") or {}).get("url") or ""
        if not name or not url:
            continue
        out.append({
            "name": name,
            "version": version,
            "url": url,
            "architectures": release.get("architectures") or [],
            # The index's own header list. Sparse — "DHT sensor library" has none
            # at all — so it is a positive signal only: presence proves the
            # header, absence proves nothing.
            "provides_includes": release.get("provides_includes") or [],
            "dependencies": [d.get("name", "") for d in
                             (release.get("dependencies") or []) if d.get("name")],
        })
    return out


def candidates_for(header: str) -> list[dict]:
    """Index entries plausibly providing `header`, best query first.

    A fused stem finds nothing for compound names: ``Adafruit_SSD1306.h`` returns
    zero hits as one token because arduino-cli matches on words, but splitting on
    separators and searching "Adafruit SSD1306" returns the real library at rank 1.
    Queries are tried in order of specificity and results merged by name, keeping
    the first (best-ranked) entry for each library.
    """
    stem_raw = re.sub(r"\.(h|hpp)$", "", header, flags=re.IGNORECASE)
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", stem_raw) if p]
    queries: list[str] = []
    if len(parts) > 1:
        # Vendor prefix first ("Adafruit SSD1306"), then the distinctive last word.
        queries.append(" ".join(parts))
        queries.append(parts[-1])
    queries.append(stem_raw)
    # CamelCase split: "DHTesp" -> "DHT esp" catches "DHT sensor library for ESPx".
    camel = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", stem_raw).strip()
    if camel and camel != stem_raw:
        queries.append(camel)

    merged: dict[str, dict] = {}
    distinctive = norm(parts[-1]) if parts else ""
    for query in dict.fromkeys(q for q in queries if q.strip()):
        for cand in _search(query):
            merged.setdefault(cand["name"], cand)
        # Stop once a library named after the distinctive word turned up, so a
        # compound header does not pay for four index queries every time.
        if distinctive and any(norm(n).startswith(distinctive) for n in merged):
            break
    return list(merged.values())


_ARCHIVE_CACHE: dict[str, list[str]] = {}


def archive_headers(url: str) -> list[str]:
    """Header file names shipped by a released archive (cached per URL)."""
    cached = _ARCHIVE_CACHE.get(url)
    if cached is not None:
        return cached
    try:
        with urllib.request.urlopen(url, timeout=90) as response:
            blob = response.read(MAX_VERIFY_BYTES)
    except Exception:  # noqa: BLE001 - unverifiable means "not a match"
        _ARCHIVE_CACHE[url] = []
        return []
    names: list[str] = []
    try:
        if url.lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                names = [pathlib.PurePosixPath(n).name for n in zf.namelist()]
        else:
            with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as tf:
                names = [pathlib.PurePosixPath(m.name).name
                         for m in tf.getmembers()]
    except Exception:  # noqa: BLE001 - partial or unknown format
        _ARCHIVE_CACHE[url] = []
        return []
    _ARCHIVE_CACHE[url] = names
    return names


def _score(cand: dict, stem: str) -> float:
    """Winner selection, mirroring espidf_compiler._find_library_for_header.

    The +100 exact-name tier must dominate everything else. The server can apply
    its +40 architecture bonus as a *tie-break* because it scores libraries that
    already proved they ship the header on disk; here every candidate is scored
    before verification, so an unweighted arch bonus let "UncleRus" (esp32,
    ships a copy of Adafruit's DHT.h) outrank "DHT sensor library" — the very
    library the header came from.
    """
    names = {norm(cand["name"])}
    if stem and stem in names:
        # Exact match wins outright; architecture cannot outvote provenance.
        return 100.0 + (40.0 if "esp32" in
                        {str(a).strip().lower() for a in cand.get("architectures") or []}
                        else 0.0)
    score = 0.0
    arch = {str(a).strip().lower() for a in cand.get("architectures") or []}
    if "esp32" in arch:
        score += 40
    if stem and any(stem in n for n in names if n):
        shortest = min((len(n) for n in names if stem in n), default=0)
        score += max(5.0, 20.0 - (shortest - len(stem)) * 0.5)
    return score


def resolve_header(header: str) -> tuple[str | None, list[str]]:
    """Return (canonical library name, transitive dependencies) for `header`.

    Confirms each candidate really ships the header before accepting it, and
    refuses to guess when two candidates tie.
    """
    stem = norm(re.sub(r"\.(h|hpp)$", "", header, flags=re.IGNORECASE))
    if not stem:
        return None, []

    target = norm(header)
    # A library already on disk is the cheapest, most certain answer, and it means
    # a warm runner (cached ~/.arduino15) does no network work at all.
    already = installed_providers().get(target)
    if already:
        return already, []

    # arduino-cli scores by substring and returns up to 70 hits, so the canonical
    # library can rank far down its own header's list ("DHT sensor library" is
    # #43 for "DHT", behind every package merely declaring esp32 support). Order
    # by how directly the package is named after the header, and verify in that
    # order — this is what makes DHT.h resolve to Adafruit's library instead of a
    # random clone that happens to bundle a copy of the same file.
    cands = candidates_for(header)

    def tier(cand: dict) -> int:
        n = norm(cand["name"])
        if n == stem:
            return 0
        if n.startswith(stem):
            return 1
        if any(part == stem for part in re.split(r"[^a-z0-9]+", cand["name"].lower()) if part):
            return 2
        if stem in n:
            return 3
        return 4

    ordered = sorted(cands, key=lambda c: (tier(c), -_score(c, stem), c["name"]))
    # Verify every candidate whose name actually references the header. Archive
    # listings are cached per URL and these packages are tens of KB, so the cost
    # is bounded; capping here is what let "DHT kxn" win while "DHT sensor
    # library" sat unexamined at position 20.
    pool = [c for c in ordered if tier(c) <= 3]

    accepted: list[tuple[int, float, dict]] = []
    for cand in pool:
        if _core_alias(header, cand["name"]):
            continue
        if any(norm(n) == target for n in archive_headers(cand["url"])):
            accepted.append((tier(cand), _score(cand, stem), cand))

    if not accepted:
        return None, []
    # Among libraries that provably ship the header, prefer the one the ecosystem
    # treats as canonical. Signals, in order:
    #   1. it declares dependencies — "DHT sensor library" needs Adafruit Unified
    #      Sensor, so installing it also fixes the link step; clones rarely do
    #   2. the index lists the header under provides_includes
    #   3. its name is a whole-word composition of the stem ("DHT sensor library"
    #      = DHT + generic noun) rather than a fused variant ("DHTlib", "dhtESP32")
    # Anything still tied is refused instead of guessed.
    words = [w for w in re.split(r"[^a-z0-9]+", header.lower()) if w]
    stem_words = {norm(w) for w in words}

    def rank(cand: dict) -> tuple:
        name_words = {norm(w) for w in re.split(r"[^a-z0-9]+", cand["name"].lower()) if w}
        whole_word = bool(stem_words & name_words) and all(
            w in stem_words or w in {"sensor", "library", "lib", "arduino", "esp32"}
            for w in name_words)
        return (
            1 if cand.get("dependencies") else 0,
            1 if any(norm(i) == target for i in cand.get("provides_includes") or []) else 0,
            1 if whole_word else 0,
            -abs(len(name_words) - 3),
        )

    scored = sorted(accepted, key=lambda a: (-sum(rank(a[2])), a[2]["name"]))
    best_rank = rank(scored[0][2])
    best = sorted({a[2]["name"] for a in scored if rank(a[2]) == best_rank})
    if len(best) > 1:
        print(f"[esp32_libs] '{header}' tied between {best}; "
              "leaving it to the compiler", file=sys.stderr)
        return None, []
    winner = next(a[2] for a in scored if a[2]["name"] == best[0])
    return winner["name"], list(winner.get("dependencies") or [])


def expand_dependencies(names: list[str], depth: int = 4) -> list[str]:
    """Transitive dependency closure using the index's own `dependencies`."""
    resolved: list[str] = []
    seen = {norm(n) for n in names}
    queue = list(names)
    while queue and depth > 0:
        current = queue.pop(0)
        for cand in _search(current):
            if norm(cand["name"]) != norm(current):
                continue
            for dep in cand.get("dependencies") or []:
                if norm(dep) not in seen:
                    seen.add(norm(dep))
                    resolved.append(dep)
                    queue.append(dep)
            break
        depth -= 1
    return resolved


# ── Planning ──────────────────────────────────────────────────────────────────

def plan_installs(sketch_dir: pathlib.Path, core_dir: pathlib.Path | None,
                  declared: list[str]) -> list[str]:
    taken = {norm(str(item).split("@", 1)[0]) for item in declared}
    taken.discard("")

    provided = core_headers(core_dir) | local_headers(sketch_dir)
    unresolved = sorted(
        h for h in find_includes(sketch_dir)
        if not is_system(h) and h not in provided
        and os.path.basename(h) not in provided
    )
    if not unresolved:
        return []

    direct: list[str] = []
    for header in unresolved:
        name, deps = resolve_header(header)
        if not name:
            print(f"[esp32_libs] {header}: no unique provider", file=sys.stderr)
            continue
        if norm(name) in taken:
            continue
        taken.add(norm(name))
        direct.append(name)
        print(f"[esp32_libs] {header} -> \"{name}\"", file=sys.stderr)
        for dep in deps:
            if norm(dep) not in taken:
                taken.add(norm(dep))
                direct.append(dep)
                print(f"[esp32_libs]   declared dependency -> \"{dep}\"",
                      file=sys.stderr)

    if not direct:
        return []
    extra = [d for d in expand_dependencies(direct) if norm(d) not in taken]
    for dep in extra:
        taken.add(norm(dep))
        print(f"[esp32_libs]   transitive dependency -> \"{dep}\"",
              file=sys.stderr)
    return direct + extra


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sketch-dir", type=pathlib.Path,
                        default=pathlib.Path("/tmp/powerx-sketch"))
    parser.add_argument("--core-dir", type=pathlib.Path, default=None)
    parser.add_argument("--declared", type=pathlib.Path, default=None)
    parser.add_argument("--out", type=pathlib.Path, default=None)
    parser.add_argument("--install", action="store_true")
    args = parser.parse_args(argv)

    declared: list[str] = []
    if args.declared and args.declared.is_file():
        try:
            loaded = json.loads(args.declared.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                declared = [str(i) for i in loaded]
        except (ValueError, OSError):
            pass

    try:
        installs = plan_installs(args.sketch_dir, args.core_dir, declared)
    except Exception as exc:  # noqa: BLE001 - must never break a build
        print(f"[esp32_libs] resolution skipped: {exc}", file=sys.stderr)
        installs = []

    payload = json.dumps(installs)
    print(payload)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as handle:
            handle.write(f"install={payload}\n")

    if args.install and installs:
        proc = _cli(["lib", "install", *installs], timeout=900)
        if proc.returncode != 0:
            print(f"[esp32_libs] install failed: "
                  f"{(proc.stderr or proc.stdout).strip()[:400]}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
