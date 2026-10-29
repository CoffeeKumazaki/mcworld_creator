#!/usr/bin/env python3
"""SKA統合ワールドの地形最下層(y=-64)の岩盤を minecraft:deny に置換し、
オペレーター以外がワールドを破壊・改変できないようにする。

- 置換対象: 各ボトムサブチャンク(y=-64〜-49)のローカルy=0にある minecraft:bedrock
  （外周の minecraft:border_block は無変更で維持）
- 除外: 同じ列に psl_ska:ska_low_ground_mesh / ska_low_antenna_pad があるカラム
  （=lowステーション円盤の下。ダイポールアンテナを設置できるよう岩盤のまま残す）
- level.dat・エンティティ・同梱パックは無変更

実行:
  uv run --with amulet-leveldb --with amulet-nbt --with numpy \
      python scripts/protect_ska_world.py <入力.mcworld> <出力.mcworld>
"""
import os
import shutil
import struct
import sys
import zipfile

import numpy as np
from leveldb import LevelDB

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from merge_ska_bedrock import TAG_SUBCHUNK  # noqa: E402
from place_ska_antennas import (  # noqa: E402
    PAD, build_storage0, parse_storage0, stateless_palette_entry,
)

MESH = "psl_ska:ska_low_ground_mesh"
BEDROCK = "minecraft:bedrock"
DENY = "minecraft:deny"
BOTTOM_SUBCHUNK_Y = -4  # y=-64 を含むサブチャンク


def protect(db):
    keys = []
    for k in db.keys():
        k = bytes(k)
        if (len(k) == 10 and k[8] == TAG_SUBCHUNK
                and struct.unpack("<b", k[9:10])[0] == BOTTOM_SUBCHUNK_Y):
            keys.append(k)
    n_deny = n_excl = n_sub = 0
    for k in keys:
        v = db.get(k)
        if BEDROCK.encode() not in v:
            continue  # 地形なし（void）
        head, idx, pal_raw, names, ver, rest = parse_storage0(v)
        bed_is = [i for i, n in enumerate(names) if n == BEDROCK]
        if not bed_is:
            continue
        station_is = [i for i, n in enumerate(names) if n in (MESH, PAD)]
        arr = idx.reshape(16, 16, 16)  # [lx, lz, ly]
        excl = (np.isin(arr, station_is).any(axis=2) if station_is
                else np.zeros((16, 16), bool))
        target = np.isin(arr[:, :, 0], bed_is) & ~excl
        if not target.any():
            n_excl += int((np.isin(arr[:, :, 0], bed_is) & excl).sum())
            continue
        if DENY in names:
            deny_i = names.index(DENY)
        else:
            deny_i = len(pal_raw)
            pal_raw.append(stateless_palette_entry(DENY, ver))
            names.append(DENY)
        arr[:, :, 0][target] = deny_i
        db.put(k, build_storage0(head, arr.reshape(4096), pal_raw, rest))
        n_deny += int(target.sum())
        n_excl += int((np.isin(arr[:, :, 0], bed_is)).sum())
        n_sub += 1
    print(f"deny placed={n_deny} station columns kept bedrock={n_excl} "
          f"subchunks modified={n_sub}/{len(keys)}")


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

    db = LevelDB(f"{workdir}/db")
    protect(db)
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
