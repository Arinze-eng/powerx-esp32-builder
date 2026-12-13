"""The coredump blanking must parse a real Espressif partition table.

The earlier fixture wrote four fake bytes ("PART") at the partitions path, so
coredump_partition() never saw a record it could parse, always returned None,
and blank_coredump_region() silently did nothing. The guest then reboot-looped
on "Core dump flash config is corrupted!" and no sketch output or pin activity
ever reached the simulator.

These records use Espressif's own layout, from
esp-idf/components/partition_table/gen_esp32part.py:
MAGIC_BYTES = b'\\xaa\\x50', STRUCT_FORMAT = '<2sBBLL16sL'. Building the fixture
from the parser's own constants would only restate the bug.
"""

import hashlib
import pathlib
import struct
import sys

ROOT = pathlib.Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import esp32_qemu_boot as boot  # noqa: E402

MAGIC = b"\xaa\x50"          # gen_esp32part.py MAGIC_BYTES
RECORD = "<2sBBLL16sL"       # magic, type, subtype, offset, size, label, flags

DEFAULT_4MB = [
    ("nvs", 1, 2, 0x9000, 0x5000),
    ("otadata", 1, 0, 0xE000, 0x2000),
    ("app0", 0, 16, 0x10000, 0x140000),
    ("app1", 0, 17, 0x150000, 0x140000),
    ("spiffs", 1, 0x81, 0x290000, 0x160000),
    ("coredump", 1, 3, 0x3F0000, 0x10000),
]


def partition_table(rows=DEFAULT_4MB) -> bytes:
    records = b"".join(
        struct.pack(RECORD, MAGIC, kind, subtype, offset, size,
                    label.encode().ljust(16, b"\x00"), 0)
        for (label, kind, subtype, offset, size) in rows
    )
    return hashlib.md5(records).digest() + records


def _build(tmp_path: pathlib.Path, rows=DEFAULT_4MB) -> dict:
    """A real-shaped partitions.bin plus stand-in bootloader and app images."""
    table = partition_table(rows)
    parts = {
        "bootloader": tmp_path / "bootloader.bin",
        "partitions": tmp_path / "partitions.bin",
        "app": tmp_path / "app.bin",
    }
    header = bytearray(24)
    header[0] = 0xE9
    header[2] = 0x02
    header[3] = 0x2F          # 4 MB flash size code
    parts["bootloader"].write_bytes(bytes(header))
    parts["partitions"].write_bytes(table)
    parts["app"].write_bytes(b"APP!" + bytes(0x40000 - 4))
    return parts


def test_finds_coredump_at_the_record_fields_espressif_writes(tmp_path) -> None:
    assert boot.coredump_partition(_build(tmp_path)) == (0x3F0000, 0x10000)


def test_does_not_confuse_size_and_label_for_offset_and_size(tmp_path) -> None:
    """The old parser read offset/size from byte 8, which is size + label text."""
    offset, size = boot.coredump_partition(_build(tmp_path))
    assert offset == 0x3F0000, "offset is at bytes 4-7, not 8-11"
    assert size == 0x10000, "size is at bytes 8-11, not the label text"


def test_no_coredump_entry_reports_none(tmp_path) -> None:
    rows = [r for r in DEFAULT_4MB if r[0] != "coredump"]
    assert boot.coredump_partition(_build(tmp_path, rows)) is None


def test_a_garbage_table_is_not_parsed(tmp_path) -> None:
    parts = _build(tmp_path)
    parts["partitions"].write_bytes(b"PART")
    assert boot.coredump_partition(parts) is None


def test_blank_coredump_region_zeroes_exactly_the_partition(tmp_path) -> None:
    parts = _build(tmp_path)
    image = bytearray(b"\xff" * (4 * 1024 * 1024))
    boot.blank_coredump_region(image, parts)
    assert image[0x3F0000:0x400000] == b"\x00" * 0x10000
    # Erased partitions elsewhere in the image are left alone.
    assert image[0x9000:0xA000] == b"\xff" * 0x1000
    assert image[0x290000:0x290010] == b"\xff" * 16


def test_arduino_flash_image_leaves_coredump_blank(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(boot, "arduino_parts", lambda sketch_dir: _build(tmp_path))
    monkeypatch.setattr(boot, "find_boot_app0", lambda: None)
    image = boot.arduino_flash_image(tmp_path, "esp32")
    assert image[0x3F0000:0x3F0010] == b"\x00" * 16
    # The application itself must survive: a wrong offset would wipe it.
    assert image[boot.APP_OFFSET:boot.APP_OFFSET + 4] == b"APP!"


def test_blank_coredump_in_table_works_on_a_merged_image() -> None:
    """The ESP-IDF lane has the table embedded, not as a separate file."""
    table = partition_table()
    image = bytearray(b"\xff" * (4 * 1024 * 1024))
    image[boot.PARTITION_TABLE_OFFSET:boot.PARTITION_TABLE_OFFSET + len(table)] = table
    boot.blank_coredump_in_table(image, boot.PARTITION_TABLE_OFFSET)
    assert image[0x3F0000:0x3F0010] == b"\x00" * 16
    # The table's first 16 bytes are the MD5 over the entries; the first record
    # magic sits at offset 16 within it.
    at = boot.PARTITION_TABLE_OFFSET
    assert image[at + 16:at + 18] == MAGIC


def test_blank_coredump_in_table_ignores_an_image_without_a_table() -> None:
    image = bytearray(b"\xff" * (4 * 1024 * 1024))
    boot.blank_coredump_in_table(image, boot.PARTITION_TABLE_OFFSET)
    assert image[0x3F0000:0x3F0010] == b"\xff" * 16


def test_coredump_beyond_the_image_is_not_erased_off_the_end(tmp_path) -> None:
    rows = [r for r in DEFAULT_4MB if r[0] != "coredump"] + [
        ("coredump", 1, 3, 0xFE0000, 0x10000)]
    image = bytearray(b"\xff" * (4 * 1024 * 1024))
    boot.blank_coredump_region(image, _build(tmp_path, rows))
    # 0xFE0000 is past a 4 MB drive: nothing may be written there.
    assert image[0x3F0000:0x400000] == b"\xff" * 0x10000
