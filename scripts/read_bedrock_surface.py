#!/usr/bin/env python3
"""統合版ワールドの LevelDB を読み、列ごとの地面の高さと水面を npz に書き出す。

make_minecraft_world.py の --seam-seed に渡す「シードの世界の地表」を作るのに使う。
シードで通常生成したワールドを Minecraft で開き、置き場所のまわりのチャンクを保存させてから読む
（手を加えていないチャンクは保存されないので、ブロックを置いて消すなどしておく）。

実行:
  uv run --with amulet-leveldb --with amulet-nbt --with numpy \
      python scripts/read_bedrock_surface.py <ワールドのフォルダ> <out.npz>

出力（配列の並びは [z, x]）:
- ground: 草木・葉・幹などを除いた一番上の固いブロックの y（水の下なら水底）。保存されていない列は -999
- water_top: 一番上が水ならその y（なければ -999）
- x0, z0: 配列の左上のブロック座標
"""
import argparse
import math
import shutil
import struct
import tempfile
from collections import defaultdict
from pathlib import Path

import numpy as np

UNKNOWN = -999
# 地面とみなさないブロック（名前の一部）
SKIP_PARTS = ("leaves", "log", "wood", "flower", "fern", "vine", "bush", "mushroom", "sapling", "snow_layer",
              "tallgrass", "short_grass", "tall_grass", "seagrass", "kelp", "lily", "reeds", "sugar_cane", "cactus",
              "bamboo", "pumpkin", "melon", "berry", "dripleaf", "azalea", "moss_carpet", "pointed_dripstone",
              "cocoa", "torch", "poppy", "dandelion", "tulip", "orchid", "allium", "bluet", "daisy", "cornflower",
              "lily_of_the_valley", "rose", "peony", "lilac", "sunflower", "mangrove_roots", "propagule",
              "sea_pickle", "coral", "web", "leaf_litter", "wildflowers", "firefly_bush")
AIR = {"minecraft:air", "minecraft:cave_air", "minecraft:void_air", "minecraft:structure_void",
       "minecraft:light_block"}


def is_skip(name):
    if name in AIR:
        return True
    n = name.split(":", 1)[-1]
    if n in ("short_grass", "tall_grass", "grass", "deadbush", "dead_bush"):
        return True
    return any(p in n for p in SKIP_PARTS)


def is_water(name):
    return name in ("minecraft:water", "minecraft:flowing_water")


def decode_subchunk(v):
    """サブチャンク（v8/v9）の第1レイヤーを (16,16,16) のパレット番号と名前一覧にする。並びは [x, z, y]。"""
    import amulet_nbt

    ver = v[0]
    if ver == 9:
        off = 3
    elif ver == 8:
        off = 2
    else:
        raise ValueError(f"未対応のサブチャンク形式 v{ver}")
    bits = v[off] >> 1
    off += 1
    if bits == 0:
        idx = np.zeros(4096, dtype=np.int64)
        n_pal = 1
        if struct.unpack("<i", v[off:off + 4])[0] == 1:
            off += 4
    else:
        bpw = 32 // bits
        nwords = math.ceil(4096 / bpw)
        words = np.frombuffer(v, dtype="<u4", count=nwords, offset=off).astype(np.int64)
        off += nwords * 4
        i = np.arange(4096)
        idx = (words[i // bpw] >> ((i % bpw) * bits)) & ((1 << bits) - 1)
        n_pal = struct.unpack("<i", v[off:off + 4])[0]
        off += 4
    names = []
    ctx = amulet_nbt.ReadContext()
    for _ in range(n_pal):
        tag = amulet_nbt.load(v[off:], little_endian=True, compressed=False,
                              string_decoder=amulet_nbt.utf8_escape_decoder, read_context=ctx)
        off += ctx.offset
        names.append(tag.compound["name"].py_str)
    return idx.reshape(16, 16, 16), names


def read_subchunks(world):
    """オーバーワールドのサブチャンクを {(cx, cz): {サブチャンク番号: 値}} で返す。ゲームが開いていても読めるよう db を写してから読む。"""
    from leveldb import LevelDB

    tmp = Path(tempfile.mkdtemp(prefix="mcwc_read_"))
    try:
        shutil.copytree(world / "db", tmp / "db", ignore=shutil.ignore_patterns("LOCK"))
        db = LevelDB(str(tmp / "db"), create_if_missing=False)
        subs = defaultdict(dict)
        for k, v in db.iterate():
            if len(k) == 10 and k[8] == 47:  # SubChunkPrefix（ディメンション番号なし = オーバーワールド）
                cx, cz = struct.unpack("<ii", k[:8])
                subs[(cx, cz)][struct.unpack("b", k[9:10])[0]] = v
        db.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return subs


def build(world, ignore_from_y=None):
    """ignore_from_y を指定すると、その Y 以上のブロックを地面として数えない
    （チャンクを保存させるために上空へ置いたブロックが残っている場合に使う）。"""
    subs = read_subchunks(world)
    if not subs:
        raise SystemExit("チャンクがありません")
    xs = [c[0] for c in subs]
    zs = [c[1] for c in subs]
    cx0, cz0 = min(xs), min(zs)
    W, D = (max(xs) - cx0 + 1) * 16, (max(zs) - cz0 + 1) * 16
    ground = np.full((D, W), UNKNOWN, np.int16)
    water_top = np.full((D, W), UNKNOWN, np.int16)
    flags_cache = {}

    for (cx, cz), chunk in subs.items():
        g = np.full((16, 16), UNKNOWN, np.int32)  # [x, z]
        wt = np.full((16, 16), UNKNOWN, np.int32)
        todo = np.ones((16, 16), bool)
        for si in sorted(chunk, reverse=True):
            try:
                idx, pal = decode_subchunk(chunk[si])
            except Exception:  # noqa: BLE001  壊れた・未対応のサブチャンクは飛ばす
                continue
            for n in pal:
                if n not in flags_cache:
                    flags_cache[n] = (is_skip(n), is_water(n))
            skip = np.array([flags_cache[n][0] for n in pal])
            wat = np.array([flags_cache[n][1] for n in pal])
            for ly in range(15, -1, -1):
                y = si * 16 + ly
                if ignore_from_y is not None and y >= ignore_from_y:
                    continue
                p = idx[:, :, ly]
                first_water = wat[p] & todo & (wt == UNKNOWN)
                wt[first_water] = y
                solid = ~skip[p] & ~wat[p] & todo
                g[solid] = y
                todo &= ~solid
                if not todo.any():
                    break
            if not todo.any():
                break
        ox, oz = (cx - cx0) * 16, (cz - cz0) * 16
        ground[oz:oz + 16, ox:ox + 16] = g.T
        water_top[oz:oz + 16, ox:ox + 16] = wt.T
    return dict(ground=ground, water_top=water_top, x0=cx0 * 16, z0=cz0 * 16, nchunks=len(subs))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("world", type=Path, help="統合版ワールドのフォルダ（db/ を含む）")
    ap.add_argument("out", type=Path, help="書き出す npz")
    ap.add_argument("--ignore-from-y", type=int, default=None,
                    help="この Y 以上のブロックを地面として数えない（上空に置いた目印が残っている場合。例: 300）")
    args = ap.parse_args()
    out = build(args.world, args.ignore_from_y)
    np.savez_compressed(args.out, **out)
    g = out["ground"]
    known = g > UNKNOWN
    print(f"chunks={out['nchunks']} 範囲 x {out['x0']}..{out['x0'] + g.shape[1] - 1} "
          f"z {out['z0']}..{out['z0'] + g.shape[0] - 1}")
    if known.any():
        print(f"地面 y {g[known].min()}..{g[known].max()}  水の列 {(out['water_top'] > UNKNOWN).sum()}")


if __name__ == "__main__":
    main()
