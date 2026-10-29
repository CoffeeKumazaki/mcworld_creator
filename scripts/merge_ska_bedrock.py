#!/usr/bin/env python3
"""2つのBedrock版SKAワールド（SKA-Mid / SKA-Low）を1つの .mcworld に統合する。

- 各ワールドの全チャンクキー（leveldb）をチャンク単位オフセットで移動
  （チャンクペイロードは無変更コピー。BlockEntityのみNBT内のx/z座標を書き換え）
- 各マップの地形最外周列の y=-64 に minecraft:border_block を埋設
  （上下無限の不可視壁。岩盤層なので景観に影響しない）
- バイオームを一括変更（Data3Dのパレット置換: mid=mesa 37, low=desert 2。雨なし）
- low のマーカーブロックを psl_ska カスタムブロックへ改名（パレット名置換）
- psl_ska アドオン(BP/RP)を .mcworld に同梱し world_*_packs.json で参照
- level.dat は low 由来（クリエイティブ）。スポーンは low の主建物玄関前。
- map_0..9 / ~local_player は破棄（座標が古くなるため）

実行:
  cd build/bedrock_merge   # mid/ low/ に各.mcworldを展開済みであること
  uv run --with amulet-leveldb --with amulet-nbt --with numpy \
      python ../../scripts/merge_ska_bedrock.py
"""
import os
import shutil
import struct
import sys
import zipfile

import numpy as np
import amulet_nbt
from amulet_nbt import ByteTag, CompoundTag, IntTag, NamedTag, StringTag
from leveldb import LevelDB

# ================= パラメータ =================
# チャンク単位オフセット（ブロック = ×16）とバイオームID
BIOME_DESERT, BIOME_MESA = 2, 37
# low のマーカーブロックは psl_ska アドオンのカスタムブロックへ差し替え
RENAME_LOW = {
    "minecraft:sea_lantern": "psl_ska:ska_low_antenna_pad",
    "minecraft:iron_block": "psl_ska:ska_low_ground_mesh",
}
WORLDS = [
    # (dir, chunk_dx, chunk_dz, biome_id, rename)
    ("mid", -188, -125, BIOME_MESA, {}),          # 南ア: (-3008,-2000) → 右下 ≈ (-510, 499)
    ("low", +188, +125, BIOME_DESERT, RENAME_LOW),  # 豪州: (+3008,+2000) → 左上 ≈ (508, -499)
]
# .mcworld に同梱する psl_ska アドオン（BP/RP のディレクトリと参照用UUID/バージョン）
PACKS = [
    ("/Users/kohei/work/ddot/pitagora_stem_lab/curriculums/square_kilometer_array"
     "/projects/SKA/BP", "behavior_packs/psl_ska_BP",
     "world_behavior_packs.json", "93ed8b52-b824-40e2-96ad-99c50ba1c7a5", [1, 0, 35]),
    ("/Users/kohei/work/ddot/pitagora_stem_lab/curriculums/square_kilometer_array"
     "/projects/SKA/RP", "resource_packs/psl_ska_RP",
     "world_resource_packs.json", "104a63ef-b9d8-46b8-8fd5-e1f284fa80e7", [1, 0, 35]),
]
# 両ワールド共通の地形ブロック範囲（シフト前・実測値）
TX0, TX1, TZ0, TZ1 = -2500, 2498, -2499, 2499
# スポーン（シフト後ブロック座標）: low 主建物の西玄関前
SPAWN = (2416, -59, 3242)
LEVEL_NAME = "SKA Observatory"
OUT_DIR = "out"
OUT_MCWORLD = "../SKA_combined.mcworld"
# ==============================================

CHUNK_TAGS = set(range(0x2B, 0x46)) | {0x76}
TAG_DATA3D = 0x2B
TAG_SUBCHUNK = 0x2F
TAG_BLOCKENTITY = 0x31
ALLOWED_BPB = (1, 2, 3, 4, 5, 6, 8, 16)
BOTTOM_SUBCHUNK_Y = -4  # y=-64 を含むサブチャンク


def nbt_seq_load(buf):
    """連続したLE NBT compoundを (tag, 消費バイト数) で順に返す。"""
    off = 0
    while off < len(buf):
        tag, ln = amulet_nbt.load(
            buf[off:], compressed=False, little_endian=True, offset=True
        )
        yield tag, ln
        off += ln


def nbt_save(tag: NamedTag) -> bytes:
    return tag.save_to(compressed=False, little_endian=True)


def shift_blockentities(value: bytes, dx: int, dz: int) -> bytes:
    """BlockEntityレコード列のNBT内 x/z 座標をシフトして再エンコード。"""
    out = []
    for tag, _ in nbt_seq_load(value):
        c = tag.compound
        if "x" in c and "z" in c:
            c["x"] = IntTag(int(c["x"]) + dx)
            c["z"] = IntTag(int(c["z"]) + dz)
        out.append(nbt_save(tag))
    return b"".join(out)


def unpack_indices(words: np.ndarray, bpb: int) -> np.ndarray:
    per = 32 // bpb
    idx = np.zeros(len(words) * per, "u2")
    mask = (1 << bpb) - 1
    for i in range(per):
        idx[i::per] = (words >> (bpb * i)) & mask
    return idx[:4096]


def pack_indices(idx: np.ndarray, bpb: int) -> bytes:
    per = 32 // bpb
    n_words = -(-4096 // per)
    padded = np.zeros(n_words * per, "u4")
    padded[:4096] = idx
    words = np.zeros(n_words, "u4")
    for i in range(per):
        words |= padded[i::per] << np.uint32(bpb * i)
    return words.astype("<u4").tobytes()


def border_palette_entry(version: int) -> bytes:
    """border_block の persistent パレットNBT（壁系ステート既定値込み）。"""
    states = CompoundTag(
        {
            "wall_connection_type_east": StringTag("none"),
            "wall_connection_type_north": StringTag("none"),
            "wall_connection_type_south": StringTag("none"),
            "wall_connection_type_west": StringTag("none"),
            "wall_post_bit": ByteTag(0),
        }
    )
    tag = NamedTag(
        CompoundTag(
            {
                "name": StringTag("minecraft:border_block"),
                "states": states,
                "version": IntTag(version),
            }
        )
    )
    return nbt_save(tag)


def patch_border(value: bytes, cols) -> bytes:
    """サブチャンク(v9)の storage0 に border_block を追加し、cols=(lx,lz)列の
    ローカルy=0 (ワールドy=-64) を border_block に置換する。"""
    assert value[0] == 9, f"unexpected subchunk version {value[0]}"
    n_storages = value[1]
    head = value[:3]
    off = 3
    hdr = value[off]
    off += 1
    assert hdr & 1 == 0, "runtime palette on disk?"
    bpb = hdr >> 1
    if bpb > 0:
        per = 32 // bpb
        n_words = -(-4096 // per)
        words = np.frombuffer(value[off : off + 4 * n_words], "<u4")
        off += 4 * n_words
        idx = unpack_indices(words, bpb)
    else:
        idx = np.zeros(4096, "u2")
    (pal_cnt,) = struct.unpack("<I", value[off : off + 4])
    off += 4
    pal_raw = []
    version = 0
    border_i = None
    for i in range(pal_cnt):
        tag, ln = amulet_nbt.load(
            value[off:], compressed=False, little_endian=True, offset=True
        )
        raw = value[off : off + ln]
        off += ln
        pal_raw.append(raw)
        version = int(tag.compound["version"])
        if str(tag.compound["name"]) == "minecraft:border_block":
            border_i = i
    rest = value[off:]  # storage1以降（無変更で温存）

    if border_i is None:
        border_i = len(pal_raw)
        pal_raw.append(border_palette_entry(version))

    idx = idx.copy()
    for lx, lz in cols:
        idx[(lx << 8) | (lz << 4) | 0] = border_i

    new_bpb = next(b for b in ALLOWED_BPB if (1 << b) >= len(pal_raw))
    out = bytearray(head)
    out.append(new_bpb << 1)
    out += pack_indices(idx, new_bpb)
    out += struct.pack("<I", len(pal_raw))
    out += b"".join(pal_raw)
    out += rest
    return bytes(out)


def rename_palette(value: bytes, mapping: dict) -> bytes:
    """サブチャンク(v9)全ストレージのパレットのブロック名を mapping で置換する。
    インデックス語列は無変更コピー（パレット数・bpbは変わらない）。"""
    out = bytearray(value[:3])
    off = 3
    for _ in range(value[1]):
        hdr = value[off]
        out.append(hdr)
        off += 1
        bpb = hdr >> 1
        if bpb > 0:
            n = 4 * (-(-4096 // (32 // bpb)))
            out += value[off : off + n]
            off += n
        (cnt,) = struct.unpack("<I", value[off : off + 4])
        out += value[off : off + 4]
        off += 4
        for _ in range(cnt):
            tag, ln = amulet_nbt.load(
                value[off:], compressed=False, little_endian=True, offset=True
            )
            raw = value[off : off + ln]
            off += ln
            new = mapping.get(str(tag.compound["name"]))
            if new is not None:
                tag.compound["name"] = StringTag(new)
                raw = nbt_save(tag)
            out += raw
    out += value[off:]
    return bytes(out)


def patch_biomes(value: bytes, biome_id: int) -> bytes:
    """Data3D（512Bハイトマップ + サブチャンクごとのバイオームパレット）の
    パレットIDをすべて biome_id に置換する。"""
    out = bytearray(value)
    off = 512
    while off < len(value):
        hdr = value[off]
        if hdr == 0xFF:  # 直下サブチャンクから継承
            off += 1
            continue
        bpb = hdr >> 1
        off += 1
        if bpb > 0:
            off += 4 * (-(-4096 // (32 // bpb)))
        (cnt,) = struct.unpack("<I", value[off : off + 4])
        off += 4
        for _ in range(cnt):
            out[off : off + 4] = struct.pack("<I", biome_id)
            off += 4
    return bytes(out)


def border_cols_for_chunk(cx: int, cz: int):
    """このチャンク内で border にすべき (lx,lz) 一覧（地形外周リング）。"""
    bx0, bx1 = cx * 16, cx * 16 + 15
    bz0, bz1 = cz * 16, cz * 16 + 15
    cols = set()
    x_lo, x_hi = max(bx0, TX0), min(bx1, TX1)
    z_lo, z_hi = max(bz0, TZ0), min(bz1, TZ1)
    if x_lo > x_hi or z_lo > z_hi:
        return cols
    if bx0 <= TX0 <= bx1:  # 西端列
        cols |= {(TX0 - cx * 16, z - cz * 16) for z in range(z_lo, z_hi + 1)}
    if bx0 <= TX1 <= bx1:  # 東端列
        cols |= {(TX1 - cx * 16, z - cz * 16) for z in range(z_lo, z_hi + 1)}
    if bz0 <= TZ0 <= bz1:  # 北端列
        cols |= {(x - cx * 16, TZ0 - cz * 16) for x in range(x_lo, x_hi + 1)}
    if bz0 <= TZ1 <= bz1:  # 南端列
        cols |= {(x - cx * 16, TZ1 - cz * 16) for x in range(x_lo, x_hi + 1)}
    return cols


def merge():
    if os.path.exists(OUT_DIR):
        shutil.rmtree(OUT_DIR)
    os.makedirs(f"{OUT_DIR}/db")
    out_db = LevelDB(f"{OUT_DIR}/db", create_if_missing=True)

    stats = {}
    for name, dxc, dzc, biome_id, rename in WORLDS:
        src = LevelDB(f"{name}/db")
        rename_src = [s.encode() for s in rename]
        n = n_be = n_border = n_skip = n_digp = n_ren = 0
        shifted_cx = []
        for k, v in src.items() if hasattr(src, "items") else (
            (k, src.get(bytes(k))) for k in src.keys()
        ):
            k = bytes(k)
            nk = None
            if len(k) in (9, 10) and k[8] in CHUNK_TAGS:
                x, z = struct.unpack("<ii", k[:8])
                nk = struct.pack("<ii", x + dxc, z + dzc) + k[8:]
                if k[8] == TAG_BLOCKENTITY and len(v):
                    v = shift_blockentities(v, dxc * 16, dzc * 16)
                    n_be += 1
                elif k[8] == TAG_DATA3D:
                    v = patch_biomes(v, biome_id)
                elif k[8] == TAG_SUBCHUNK and len(k) == 10:
                    if rename_src and any(s in v for s in rename_src):
                        v = rename_palette(v, rename)
                        n_ren += 1
                    if struct.unpack("<b", k[9:10])[0] == BOTTOM_SUBCHUNK_Y:
                        cols = border_cols_for_chunk(x, z)
                        if cols:
                            v = patch_border(v, cols)
                            n_border += 1
                shifted_cx.append(x + dxc)
            elif len(k) in (13, 14) and k[12] in CHUNK_TAGS:
                x, z, dim = struct.unpack("<iii", k[:12])
                nk = struct.pack("<iii", x + dxc, z + dzc, dim) + k[12:]
            elif k.startswith(b"digp") and len(k) in (12, 16):
                x, z = struct.unpack("<ii", k[4:12])
                nk = b"digp" + struct.pack("<ii", x + dxc, z + dzc) + k[12:]
                if len(v):
                    print(f"WARN: non-empty digp in {name} at ({x},{z})")
                n_digp += 1
            else:
                n_skip += 1
                continue
            out_db.put(nk, v)
            n += 1
        src.close()
        stats[name] = dict(
            keys=n, blockentity=n_be, border_chunks=n_border,
            renamed_subchunks=n_ren, digp=n_digp, skipped=n_skip,
            cx_range=(min(shifted_cx), max(shifted_cx)),
        )
        print(f"[{name}] {stats[name]}")
    out_db.close()

    # ---- level.dat: low 由来 + スポーン/名前 ----
    with open("low/level.dat", "rb") as f:
        storage_ver, _ = struct.unpack("<ii", f.read(8))
        data = f.read()
    named = amulet_nbt.load(data, compressed=False, little_endian=True)
    c = named.compound
    c["LevelName"] = StringTag(LEVEL_NAME)
    c["SpawnX"], c["SpawnY"], c["SpawnZ"] = (
        IntTag(SPAWN[0]), IntTag(SPAWN[1]), IntTag(SPAWN[2]),
    )
    payload = nbt_save(named)
    with open(f"{OUT_DIR}/level.dat", "wb") as f:
        f.write(struct.pack("<ii", storage_ver, len(payload)))
        f.write(payload)

    # ---- psl_ska アドオンの参照JSON ----
    import json
    for _, _, ref_json, uuid, ver in PACKS:
        with open(f"{OUT_DIR}/{ref_json}", "w") as f:
            json.dump([{"pack_id": uuid, "version": ver}], f)

    # ---- .mcworld へパッケージ（BP/RP 同梱） ----
    with zipfile.ZipFile(OUT_MCWORLD, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(f"{OUT_DIR}/level.dat", "level.dat")
        for _, _, ref_json, _, _ in PACKS:
            zf.write(f"{OUT_DIR}/{ref_json}", ref_json)
        for fn in sorted(os.listdir(f"{OUT_DIR}/db")):
            zf.write(f"{OUT_DIR}/db/{fn}", f"db/{fn}")
        for src_dir, arc_prefix, _, _, _ in PACKS:
            for root, _, files in os.walk(src_dir):
                for fn in sorted(files):
                    if fn == ".DS_Store":
                        continue
                    p = os.path.join(root, fn)
                    zf.write(p, f"{arc_prefix}/{os.path.relpath(p, src_dir)}")
    print(f"wrote {OUT_MCWORLD} ({os.path.getsize(OUT_MCWORLD)/1e6:.0f} MB)")

    # mid と low のシフト後チャンクx範囲が重ならないことを確認
    m0, m1 = stats["mid"]["cx_range"]
    l0, l1 = stats["low"]["cx_range"]
    assert m1 < l0 or l1 < m0, f"chunk ranges overlap! mid={m0,m1} low={l0,l1}"
    print(f"ok: mid cx[{m0},{m1}] / low cx[{l0},{l1}] disjoint")


if __name__ == "__main__":
    merge()
