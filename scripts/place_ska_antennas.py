#!/usr/bin/env python3
"""SKA統合ワールド(.mcworld)から「アンテナ全設置済み」答え合わせワールドを作る。

- low: 全 psl_ska:ska_low_antenna_pad の1つ上に psl_ska:dipole_antenna ブロックを設置
  （上が空気でない=設置済み等はスキップ）
- mid: 全 minecraft:sea_lantern（=ディッシュマーカー。low側はpadに改名済みなので
  統合ワールドに残るsea_lanternはmidの140基のみ）の1つ上に minecraft:ender_dragon
  エンティティ（psl_skaアドオンでSKA-midアンテナに乗っ取り済み・antenna_kind既定0）を配置
  （既にアンテナが立っているマーカーはスキップ）

プレイ済みワールドにも安全: 既存actor/digest/AutonomousEntityListは保持し追記のみ。
同梱のBP/RP・world_icon等は入力のものをそのまま維持する。

エンティティはleveldbのactor storage（actorprefix/digp, 1.18.30+形式）へ直接書く。
キー形式はAmulet-Core ActorCounter準拠:
  session = level.dat worldStartCount を符号付きint32化した値（書き戻し時に-1して衝突防止）
  actorキー = b"actorprefix" + pack(">ii", -session, uid)
  UniqueID = unpack(">q", pack(">ii", session, uid))
  StorageKey = actorキー後半8バイト（StringTag, utf8_escapeエンコード）
さらに各チャンクへ ActorDigestVersion(0x41)=b"\\x00" を書き、ワールドロード時の
実体化に必要な AutonomousEntityList へも同一NBTを登録する（実機検証済みの必須要件）。

実行:
  uv run --with amulet-leveldb --with amulet-nbt --with numpy \
      python scripts/place_ska_antennas.py <入力.mcworld> <出力.mcworld>
"""
import os
import shutil
import struct
import sys
import zipfile

import numpy as np
import amulet_nbt
from amulet_nbt import (
    ByteTag, CompoundTag, FloatTag, IntTag, ListTag, LongTag, NamedTag,
    ShortTag, StringTag, utf8_escape_decoder, utf8_escape_encoder,
)
from leveldb import LevelDB

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from merge_ska_bedrock import (  # noqa: E402
    ALLOWED_BPB, TAG_SUBCHUNK, nbt_save, pack_indices, unpack_indices,
)

PAD = "psl_ska:ska_low_antenna_pad"
DIPOLE = "psl_ska:dipole_antenna"
MARKER = "minecraft:sea_lantern"
AIR = "minecraft:air"
LEVEL_NAME_SUFFIX = " (完成版)"
SKIP_RADIUS = 2.0  # 既存アンテナがこの距離内にあるマーカーはスキップ[block]


def parse_storage0(v):
    """subchunk v9 → (head, idx4096, pal_raw[], pal_names[], version, rest)"""
    assert v[0] == 9, f"unexpected subchunk version {v[0]}"
    off = 3
    hdr = v[off]
    off += 1
    assert hdr & 1 == 0, "runtime palette on disk?"
    bpb = hdr >> 1
    if bpb:
        n_words = -(-4096 // (32 // bpb))
        idx = unpack_indices(np.frombuffer(v[off : off + 4 * n_words], "<u4"), bpb)
        off += 4 * n_words
    else:
        idx = np.zeros(4096, "u2")
    (cnt,) = struct.unpack("<I", v[off : off + 4])
    off += 4
    pal_raw, names, version = [], [], 0
    for _ in range(cnt):
        tag, ln = amulet_nbt.load(
            v[off:], compressed=False, little_endian=True, offset=True
        )
        pal_raw.append(v[off : off + ln])
        names.append(str(tag.compound["name"]))
        version = int(tag.compound["version"])
        off += ln
    return v[:3], idx.copy(), pal_raw, names, version, v[off:]


def build_storage0(head, idx, pal_raw, rest):
    bpb = next(b for b in ALLOWED_BPB if (1 << b) >= len(pal_raw))
    out = bytearray(head)
    out.append(bpb << 1)
    out += pack_indices(idx, bpb)
    out += struct.pack("<I", len(pal_raw))
    out += b"".join(pal_raw)
    out += rest
    return bytes(out)


def stateless_palette_entry(name, version):
    return nbt_save(NamedTag(CompoundTag(
        name=StringTag(name), states=CompoundTag(), version=IntTag(version)
    )))


def place_dipoles(db):
    """全padの1つ上（空気のみ）にdipole_antennaを置く。"""
    placed = blocked = 0
    edits = []
    for k in db.keys():
        k = bytes(k)
        if len(k) == 10 and k[8] == TAG_SUBCHUNK and PAD.encode() in db.get(k):
            edits.append(k)
    for k in edits:
        v = db.get(k)
        head, idx, pal_raw, names, ver, rest = parse_storage0(v)
        pad_is = {i for i, n in enumerate(names) if n == PAD}
        if not pad_is:
            continue
        try:
            air_i = names.index(AIR)
        except ValueError:
            air_i = None
        dip_i = names.index(DIPOLE) if DIPOLE in names else None
        changed = False
        for lin in np.nonzero(np.isin(idx, list(pad_is)))[0]:
            ly = lin & 15
            assert ly < 15, f"pad at subchunk top y in {k.hex()}"  # 実データはy=-60のみ
            above = lin + 1
            if air_i is None or idx[above] != air_i:
                if names[idx[above]] != AIR:
                    blocked += 1
                    continue
            if dip_i is None:
                dip_i = len(pal_raw)
                pal_raw.append(stateless_palette_entry(DIPOLE, ver))
                names.append(DIPOLE)
            idx[above] = dip_i
            placed += 1
            changed = True
        if changed:
            db.put(k, build_storage0(head, idx, pal_raw, rest))
    print(f"low: dipole_antenna placed={placed} blocked(non-air above)={blocked} "
          f"subchunks={len(edits)}")
    return placed


def find_markers(db):
    """統合ワールドに残る sea_lantern（=midディッシュマーカー）の座標一覧。"""
    pos = []
    for k in db.keys():
        k = bytes(k)
        if len(k) == 10 and k[8] == TAG_SUBCHUNK:
            v = db.get(k)
            if MARKER.encode() not in v:
                continue
            cx, cz = struct.unpack("<ii", k[:8])
            sy = struct.unpack("<b", k[9:10])[0]
            _, idx, _, names, _, _ = parse_storage0(v)
            for i, n in enumerate(names):
                if n != MARKER:
                    continue
                for lin in np.nonzero(idx == i)[0]:
                    lx, ly, lz = lin >> 8, lin & 15, (lin >> 4) & 15
                    pos.append((cx * 16 + lx, sy * 16 + ly, cz * 16 + lz))
    return sorted(pos)


def _empty_item():
    return CompoundTag(Count=ByteTag(0), Damage=ShortTag(0),
                       Name=StringTag(""), WasPickedUp=ByteTag(0))


def _attr(name, base, cur, dmin, dmax, mn=None, mx=None):
    return CompoundTag({
        "Base": FloatTag(base), "Current": FloatTag(cur),
        "DefaultMax": FloatTag(dmax), "DefaultMin": FloatTag(dmin),
        "Max": FloatTag(mx if mx is not None else dmax),
        "Min": FloatTag(mn if mn is not None else dmin),
        "Name": StringTag(name),
    })


F32MAX = 3.4028234663852886e+38


def antenna_actor_nbt(x, y, z, session, uid):
    """実機で設置した個体（entity_placer由来）のセーブNBTを完全再現する。
    最小構成NBTだとロード時に実体化拒否→digestから除去されるため、
    Attributes等を含むフルセットで書く（Pos/UniqueID/StorageKeyのみ可変）。"""
    key = struct.pack(">ii", -session, uid)
    unique_id = struct.unpack(">q", struct.pack(">ii", session, uid))[0]
    zero_b = ("canPickupItems", "Chested", "Color", "Color2", "Dead",
              "hasBoundOrigin", "Invulnerable", "IsAngry", "IsBaby", "IsEating",
              "IsGliding", "IsIllagerCaptain", "IsOrphaned", "IsOutOfControl",
              "IsPregnant", "IsRoaring", "IsScared", "IsStunned", "IsSwimming",
              "IsTamed", "IsTrusting", "LootDropped", "NaturalSpawn", "OnGround",
              "Saddled", "Sheared", "ShowBottom", "Sitting", "SpawnedByNight",
              "Surface")
    zero_i = ("boundX", "boundY", "boundZ", "LastDimensionId", "MarkVariant",
              "PortalCooldown", "SkinID", "Strength", "StrengthMax",
              "TradeExperience", "TradeTier", "Variant")
    c = CompoundTag({
        "Armor": ListTag([_empty_item() for _ in range(5)]),
        "Attributes": ListTag([
            _attr("minecraft:health", 20.0, 20.0, 0.0, F32MAX),
            _attr("minecraft:follow_range", 16.0, 16.0, 0.0, 2048.0),
            _attr("minecraft:knockback_resistance", 1.0, 1.0, -2.0, 1.0),
            _attr("minecraft:movement", 0.7, 0.7, 0.0, F32MAX),
            _attr("minecraft:underwater_movement", 0.02, 0.02, 0.0, F32MAX),
            _attr("minecraft:lava_movement", 0.02, 0.02, 0.0, F32MAX),
            _attr("minecraft:absorption", 0.0, 0.0, 0.0, 16.0),
            _attr("minecraft:luck", 0.0, 0.0, -1024.0, 1024.0),
            _attr("minecraft:friction_modifier", 1.0, 1.0, 0.0, 256.0),
            _attr("minecraft:bounciness", 0.0, 0.0, 0.0, 1.0),
            _attr("minecraft:air_drag_modifier", 1.0, 1.0, 0.0, 256.0),
        ]),
        "definitions": ListTag([StringTag("+minecraft:ender_dragon")]),
        "identifier": StringTag("minecraft:ender_dragon"),
        "internalComponents": CompoundTag({
            "EntityStorageKeyComponent": CompoundTag(
                {"StorageKey": StringTag(utf8_escape_decoder(key))}
            )
        }),
        "DeathTime": ShortTag(0), "HurtTime": ShortTag(0),
        "FallDistance": FloatTag(0.0),
        "hasSetCanPickupItems": ByteTag(1),
        "IsAutonomous": ByteTag(1), "IsGlobal": ByteTag(1),
        "Persistent": ByteTag(1),
        "LeasherID": LongTag(-1), "OwnerNew": LongTag(-1),
        "TargetID": LongTag(-1),
        "Mainhand": ListTag([_empty_item()]),
        "Offhand": ListTag([_empty_item()]),
        "Motion": ListTag([FloatTag(0.0), FloatTag(0.0), FloatTag(0.0)]),
        "Pos": ListTag([FloatTag(x + 0.5), FloatTag(y), FloatTag(z + 0.5)]),
        # yaw180=北向き（0だと逆向き。実機placer設置個体も≈±180だった）
        "Rotation": ListTag([FloatTag(180.0), FloatTag(0.0)]),
        "properties": CompoundTag({"psl_ska:antenna_kind": IntTag(0)}),
        "Tags": ListTag([]),
        "UniqueID": LongTag(unique_id),
    })
    for name in zero_b:
        c[name] = ByteTag(0)
    for name in zero_i:
        c[name] = IntTag(0)
    payload = NamedTag(c).save_to(
        compressed=False, little_endian=True, string_encoder=utf8_escape_encoder
    )
    return key, payload, c


def existing_dragon_positions(db):
    """既にワールドに居る ender_dragon（=設置済みmidアンテナ）の位置一覧。"""
    pos = []
    for k in db.keys():
        k = bytes(k)
        if k.startswith(b"actorprefix"):
            t = amulet_nbt.load(db.get(k), compressed=False, little_endian=True,
                                string_decoder=utf8_escape_decoder).compound
            if str(t.get("identifier", "")) == "minecraft:ender_dragon":
                p = t["Pos"]
                pos.append((float(p[0]), float(p[2])))
    return pos


def place_mid_antennas(db, session):
    markers = find_markers(db)
    existing = existing_dragon_positions(db)
    print(f"mid: dish markers (sea_lantern) = {len(markers)}, "
          f"existing antennas = {len(existing)}")
    by_chunk = {}
    compounds = []
    uid = 0
    skipped = 0
    for x, y, z in markers:
        ex, ez = x + 0.5, z + 0.5
        if any((ex - px) ** 2 + (ez - pz) ** 2 <= SKIP_RADIUS ** 2
               for px, pz in existing):
            skipped += 1
            continue
        key, payload, c = antenna_actor_nbt(x, y + 1, z, session, uid)
        db.put(b"actorprefix" + key, payload)
        by_chunk.setdefault((x >> 4, z >> 4), []).append(key)
        compounds.append(c)
        uid += 1
    for (cx, cz), keys in by_chunk.items():
        ck = struct.pack("<ii", cx, cz)
        try:
            old = db.get(b"digp" + ck)  # 既存ref（NPC等）は保持して追記
        except KeyError:
            old = b""
        db.put(b"digp" + ck, old + b"".join(keys))
        # ActorDigestVersion(0x41)が無いチャンクではゲームがdigestを読まない
        try:
            db.get(ck + b"\x41")
        except KeyError:
            db.put(ck + b"\x41", b"\x00")
    # IsGlobal/IsAutonomousなエンティティはワールドロード時に
    # AutonomousEntityList から実体化される（digestだけでは出現しない・実機検証）。
    # 実機でplacer設置した個体もdigestとこのリストの両方に保存されていた。
    try:
        old_list = amulet_nbt.load(
            db.get(b"AutonomousEntities"), compressed=False, little_endian=True,
            string_decoder=utf8_escape_decoder,
        ).compound["AutonomousEntityList"]
    except KeyError:
        old_list = ListTag([])
    for c in compounds:
        old_list.append(c)
    auto = NamedTag(CompoundTag(
        {"AutonomousEntityList": old_list}
    )).save_to(compressed=False, little_endian=True,
               string_encoder=utf8_escape_encoder)
    db.put(b"AutonomousEntities", auto)
    print(f"mid: placed={uid} skipped(already built)={skipped} "
          f"digp chunks={len(by_chunk)} autonomous list={len(old_list)}")
    return uid


def main():
    if len(sys.argv) != 3:
        sys.exit(f"usage: {sys.argv[0]} <入力.mcworld> <出力.mcworld>")
    src_mcworld, out_mcworld = sys.argv[1], sys.argv[2]
    workdir = os.path.splitext(out_mcworld)[0] + ".work"
    if os.path.exists(workdir):
        shutil.rmtree(workdir)
    os.makedirs(workdir)
    with zipfile.ZipFile(src_mcworld) as zf:
        zf.extractall(workdir)

    # ---- level.dat: session取得 + worldStartCount更新 + 名前 ----
    with open(f"{workdir}/level.dat", "rb") as f:
        storage_ver, _ = struct.unpack("<ii", f.read(8))
        named = amulet_nbt.load(f.read(), compressed=False, little_endian=True)
    c = named.compound
    session = int(c.get("worldStartCount", LongTag(0xFFFFFFFF)))
    session -= (session & 0x80000000) << 1  # 符号付きint32化（Amulet準拠）
    c["worldStartCount"] = LongTag((session - 1) & 0xFFFFFFFF)
    name = str(c.get("LevelName", StringTag("SKA Observatory")))
    if LEVEL_NAME_SUFFIX.strip() not in name:
        name += LEVEL_NAME_SUFFIX
    c["LevelName"] = StringTag(name)
    payload = nbt_save(named)
    with open(f"{workdir}/level.dat", "wb") as f:
        f.write(struct.pack("<ii", storage_ver, len(payload)))
        f.write(payload)
    print(f"LevelName: {name}  session: {session}")

    db = LevelDB(f"{workdir}/db")
    place_dipoles(db)
    place_mid_antennas(db, session)
    db.close()

    with zipfile.ZipFile(out_mcworld, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(workdir):
            for fn in sorted(files):
                if fn == ".DS_Store":
                    continue
                p = os.path.join(root, fn)
                zf.write(p, os.path.relpath(p, workdir))
    shutil.rmtree(workdir)
    print(f"wrote {out_mcworld} ({os.path.getsize(out_mcworld)/1e6:.0f} MB)")


if __name__ == "__main__":
    main()
