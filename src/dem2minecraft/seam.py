"""地図の外周に帯を作り、シードで通常生成される世界の地表へなだらかにつなぐ。

make_minecraft_world.py の --seam-seed から使う。地図のまわりに帯の列を足し、帯の外の縁を
チャンク境界（16 の倍数）にそろえる。帯の外は、取り込んだ先のゲームがシードから生成する。

- 高さ: 地図の縁の高さを外へ延ばした値から、シードの地表へ smoothstep で移す。帯の外の縁ではシードの地表と一致する。
  進み具合はなめらかなゆらぎでずらし、水際や等高線が縁と平行な直線にならないようにする。
  inner（ブロック。1 つの値か、西・東・北・南の 4 つ）を指定すると、地図の縁から内側 inner ブロックも移り変わりに使い、
  地図の高さをシードの地表へ少しずつ近づける。地図の起伏の形は残し、シードとの高さの差をなめらかにしたもの
  だけを足す。差は帯の外の縁での値を内側へ延ばして使う（地図の下のシードの地形は使わない）。
  シードの細かい起伏は帯の外の縁の近くでだけ合わせる
  （地図と周りの高さの差が大きいとき、帯だけでは坂が急になるため。地図の中のこの範囲は実際の地形と変わる）。
- 水: 帯の中で水面（sea_y）より低い所は水面まで水で満たす（シードの湖や海と一続きになる）。
- 出口の川: 地図の縁で水かつ水面以下の列は、帯の中も川底を水面の 3 下にして外へ延ばす。
- 岸: 帯の中の水底と、帯の水から 3 ブロック以内で水面+1 以下の地面は砂にする。
  ただし出口の川は、地図の縁の近くでは地図の川と同じ土の川床・草の岸のままにし、外へ行くほど砂に移す。

シードの地表は scripts/read_bedrock_surface.py で書き出した npz（ground, water_top, x0, z0）。
"""
import numpy as np

UNKNOWN = -999
CHUNK = 16
DELTA_SIGMA = 48  # 地図の中で足す「シードとの高さの差」をなめらかにする幅（ブロック）
RIVER_FADE = 48  # 水面の高さの川のまわりで、足す量を 0 から元へ戻す距離（ブロック）
PROTECT_FADE = 64  # 変えない範囲のまわりで、足す量を 0 から元へ戻す距離（ブロック）
EXT_SIGMA = 12  # 帯の中で地図の縁の高さを広げるぼかしの幅（ブロック）
EDGE_BLEND = 32  # 帯に入ってから、縁の高さを広げた高さへ移し終えるまでの距離（ブロック）
EXT_ITERS = 40  # そのぼかしを繰り返す回数（広がる距離はおよそ EXT_SIGMA * sqrt(EXT_ITERS)）
EXIT_FLARE = 60  # 出口の川を帯の外の縁までに広げる幅（ブロック、片側）
RIVER_VALLEY = 24  # 延ばした川の岸の外を谷のように下げる幅（ブロック。坂は 1 ブロックに 1 段）
MIN_TARGET_WATER = 400  # 上流の川を延ばす行き先にする水辺の最小の大きさ（列）
SPRING_TAPER = 200  # 上流の川を先細りにする速さ（進み具合 t0 が 0.05 増えるごとに、岸から 10 ブロック水を抜く）
BED_BLEND = 80  # 出口の川で、地図と同じ土の川床から砂へ移す目安の距離（境目は地図の縁から 20〜60 ブロックあたりでゆらぐ）


def load_seed_surface(path):
    s = np.load(path)
    return s["ground"].astype(np.float32), int(s["x0"]), int(s["z0"])


def _align_down(v):
    return (v // CHUNK) * CHUNK


def build_band(map_y, map_water, map_x0, map_z0, seed_path, band, warp=0.6, noise_seed=1, sea_y=62, inner=0,
               protect=None):
    """帯の列と、地図の縁の内側 inner ブロックの列を作る。inner は 1 つの値か (西, 東, 北, 南)。

    map_y: 地図の各列の地表 Y（[z, x]、int）。
    map_water: 地図の各列が水か（[z, x]、bool）。
    protect: 地図の各列を変えないか（[z, x]、bool、省略可）。inner で高さを下げるとき、この範囲は高さも水も変えず、
      近づくほど下げる量を 0 へ近づける。
    map_x0, map_z0: map_y[0, 0] のブロック座標。

    返り値: dict(x, z, y, fill_sea, fill_to, sand, dirt, is_map, dry) … 移り変わりの範囲の列（1 次元配列。fill_to は
      満たす水の水面、dirt は川床を土にする列、is_map は地図の中の列、dry は水を抜いた地図の川の列）、と情報の dict。
    """
    from scipy.ndimage import binary_dilation, distance_transform_edt, gaussian_filter

    H, W = map_y.shape
    mx1, mz1 = map_x0 + W - 1, map_z0 + H - 1
    # 帯の外の縁をチャンク境界へ外向きにそろえる（辺ごとに帯の幅が少し変わる）
    ax0, az0 = _align_down(map_x0 - band), _align_down(map_z0 - band)
    ax1, az1 = _align_down(mx1 + band + CHUNK) - 1, _align_down(mz1 + band + CHUNK) - 1
    AW, AH = ax1 - ax0 + 1, az1 - az0 + 1
    bw, be = map_x0 - ax0, ax1 - mx1  # 西・東の帯の幅
    bn, bs = map_z0 - az0, az1 - mz1  # 北・南の帯の幅

    seed_g, sx0, sz0 = load_seed_surface(seed_path)
    iz0, ix0 = az0 - sz0, ax0 - sx0
    if iz0 < 0 or ix0 < 0 or iz0 + AH > seed_g.shape[0] or ix0 + AW > seed_g.shape[1]:
        raise ValueError(f"シードの地表のデータが帯の範囲 x {ax0}..{ax1} z {az0}..{az1} を覆っていません "
                         f"（データは x {sx0}..{sx0 + seed_g.shape[1] - 1} z {sz0}..{sz0 + seed_g.shape[0] - 1}）")
    sg = seed_g[iz0:iz0 + AH, ix0:ix0 + AW]

    zz, xx = np.indices((AH, AW))
    wx, wz = xx + ax0, zz + az0  # ブロック座標
    tz = np.clip(wz - map_z0, 0, H - 1)
    tx = np.clip(wx - map_x0, 0, W - 1)
    ext = map_y[tz, tx].astype(np.float32)  # 一番近い地図の縁の高さ
    is_map = (wx >= map_x0) & (wx <= mx1) & (wz >= map_z0) & (wz <= mz1)
    iw, ie, i_n, i_s = (inner,) * 4 if np.isscalar(inner) else inner
    if min(iw, ie, i_n, i_s) < 0 or iw + ie >= W or i_n + i_s >= H:
        # 反対側の辺の内側まで届くと、地図の縁で進み具合がとぎれて段差になる
        raise ValueError(f"inner（西,東,北,南）={iw},{ie},{i_n},{i_s} が大きすぎます。"
                         f"西+東 < 地図の幅 {W}、北+南 < 地図の高さ {H} にしてください")

    # 移り変わりの進み具合 t0: 地図の縁から内側 inner の所で 0、帯の外の縁で 1。軸ごとに求めて大きい方
    def axis_t(w, lo, hi, b_lo, b_hi, i_lo, i_hi):
        out_lo = (i_lo + (lo - w)) / (i_lo + b_lo)
        out_hi = (i_hi + (w - hi)) / (i_hi + b_hi)
        in_lo = (i_lo - (w - lo)) / (i_lo + b_lo)
        in_hi = (i_hi - (hi - w)) / (i_hi + b_hi)
        return np.where(w < lo, out_lo, np.where(w > hi, out_hi, np.maximum(in_lo, in_hi)))

    ax_t = axis_t(wx, map_x0, mx1, bw, be, iw, ie)
    az_t = axis_t(wz, map_z0, mz1, bn, bs, i_n, i_s)
    t0 = np.clip(np.maximum(ax_t, az_t), 0, 1).astype(np.float32)
    in_band = ~is_map
    zone = t0 > 0  # 帯の全部と、地図の縁の内側 inner の範囲
    # 帯の中で縁に垂直な向きか（角の帯でない）: 出口の川を延ばすのに使う
    fx = (wx < map_x0) | (wx > mx1)
    fz = (wz < map_z0) | (wz > mz1)

    unknown = zone & (sg <= UNKNOWN)
    outer = in_band & (t0 >= 1)
    if (unknown & outer).any():
        uz, ux = np.nonzero(unknown & outer)
        raise ValueError(f"帯の外の縁でシードの地表が分からない列が {len(uz)} あります"
                         f"（x {ax0 + ux.min()}..{ax0 + ux.max()} z {az0 + uz.min()}..{az0 + uz.max()}）。"
                         "そのあたりのチャンクを保存させてから読み直してください")
    if unknown.any():
        print(f"[WARN] 帯の内側でシードの地表が分からない列 {int(unknown.sum())}（地図の高さで埋めます）")
    seed_known = sg > UNKNOWN
    base = np.where(is_map, map_y[tz, tx], ext).astype(np.float32)  # 地図の中は地図の高さ、帯は縁の高さ
    sg = np.where(seed_known, sg, base)

    # 帯の中での進み具合（地図の縁で 0、帯の外の縁で 1）。inner が 0 なら t0 と同じ
    fx_out = np.where(wx < map_x0, (map_x0 - wx) / bw, np.where(wx > mx1, (wx - mx1) / be, 0.0))
    fz_out = np.where(wz < map_z0, (map_z0 - wz) / bn, np.where(wz > mz1, (wz - mz1) / bs, 0.0))
    u0 = np.clip(np.maximum(fx_out, fz_out), 0, 1).astype(np.float32)

    rng = np.random.default_rng(noise_seed)
    n1 = gaussian_filter(rng.standard_normal((AH, AW)), 24)
    n2 = gaussian_filter(rng.standard_normal((AH, AW)), 6)
    noise = 0.8 * np.clip(n1 / n1.std(), -2, 2) / 2 + 0.2 * np.clip(n2 / n2.std(), -2, 2) / 2
    # ゆらぎは帯の中だけにかける（地図の中では高さの差が大きく、ゆらぎがそのまま大きな凸凹になるため）
    t = np.clip(t0 + warp * noise * 4 * u0 * (1 - u0), 0, 1)
    w = t * t * (3 - 2 * t)  # 0 で地図の縁、1 でシード
    if max(iw, ie, i_n, i_s) > 0:
        # 帯の中では、縁の高さを縁と垂直に延ばすと、縁の凸凹が平行な線になり、整数に丸めた段がそろって筋に見える。
        # 地図の列を固定したまま帯をぼかすのを繰り返し、熱が伝わるように縁の高さをなめらかに広げる
        # （地図の縁では元の高さ）。シードとの差はこの高さから計算するので、帯の外の縁ではシードの地表と一致する
        spread = base.copy()
        for _ in range(EXT_ITERS):
            spread = gaussian_filter(spread, EXT_SIGMA)
            spread[is_map] = base[is_map]
        # ぼかしは地図の内側の高さも混ぜるので、帯の最初の列が地図の縁の高さとずれる。
        # 帯に入って EDGE_BLEND ブロックまでは、縁の高さから広げた高さへ少しずつ移す（縁では必ず地図と同じ高さ）
        dist_out = np.maximum(np.maximum(map_x0 - wx, wx - mx1), np.maximum(map_z0 - wz, wz - mz1))
        r = np.clip(dist_out / EDGE_BLEND, 0, 1)
        r = r * r * (3 - 2 * r)
        base = np.where(is_map, base, (1 - r) * ext + r * spread)
    delta = sg - base  # シードの地表と、地図（帯では縁から広げた高さ）の差
    if max(iw, ie, i_n, i_s) > 0:
        # 地図の中では差をなめらかにして足す（地図の起伏の形を残し、シードの細かい起伏を持ち込まない）。
        # 帯の中では、地図の縁でなめらかな差、帯の外の縁で元の差になるよう移す
        u = u0 * u0 * (3 - 2 * u0)
        # 地図の下のシードの地形は見えず、使うと湖などのくぼみを持ち込むので、帯の外の縁での差だけを使う。
        # 東西の辺と南北の辺の外の縁へ垂直に写した点の差を、それぞれなめらかにし、
        # 近い辺ほど重く混ぜる（角で切り替わりの筋が出ないように）
        ex = np.where(wx - map_x0 <= mx1 - wx, ax0, ax1) - ax0
        ez = np.where(wz - map_z0 <= mz1 - wz, az0, az1) - az0
        cx = np.clip(wx, ax0, ax1) - ax0
        cz = np.clip(wz, az0, az1) - az0
        d_x = gaussian_filter(delta[cz, ex], DELTA_SIGMA)  # 西か東の外の縁
        d_z = gaussian_filter(delta[ez, cx], DELTA_SIGMA)  # 北か南の外の縁
        kx, kz = np.clip(ax_t, 0, 1) ** 4, np.clip(az_t, 0, 1) ** 4
        edge_delta = np.where(kx + kz > 0, (kx * d_x + kz * d_z) / np.maximum(kx + kz, 1e-9), 0.0)
        delta = (1 - u) * edge_delta + u * delta
        # 水面の高さの川（出口へ続く川）のまわりでは、足す量を川からの距離に応じて 0 へ近づける
        # （川の高さを保ちつつ、川岸を崖にしない）。帯の中では、地図の縁での減らし方から、
        # 帯の外の縁で 1（＝シードの地表）へ移す（地図の縁でも外の縁でも高さがつながる）
        # 変えない範囲（protect）のまわりも同じように、距離に応じて足す量を 0 へ近づける
        def fade(mask, dist):
            k = np.clip(distance_transform_edt(~mask) / dist, 0, 1)
            return k * k * (3 - 2 * k)

        keep = np.ones((H, W), np.float64)
        sea_river_map = map_water & (map_y <= sea_y)
        if sea_river_map.any():
            keep *= fade(sea_river_map, RIVER_FADE)
        if protect is not None and protect.any():
            keep *= fade(protect, PROTECT_FADE)
        keep_edge = keep[tz, tx]  # 地図の中は自分、帯は一番近い地図の縁の値
        atten = np.where(is_map, keep_edge, keep_edge + (1 - keep_edge) * u)
        Y = np.round(base + w * atten * delta).astype(np.int32)
    else:
        Y = np.round((1 - w) * base + w * sg).astype(np.int32)

    # 出口の川: 地図の縁で水かつ水面以下の列を、縁に垂直な向きへ延ばす（角の帯は対象外）
    edge_exit = map_water[tz, tx] & (map_y[tz, tx] <= sea_y) & in_band & ~(fx & fz)
    # 延ばす範囲は位置（t0）で決める。ゆらぎで重みが先に 1 になっても途中で途切れないように
    chan = edge_exit & (t0 < 1)
    exit_zone = np.zeros((AH, AW), bool)  # 出口の川を広げた水路とその岸（帯の中）
    if chan.any():
        # 水路から離れるほど川底の上限を上げて岸を坂にし、帯の外ほど水路の幅を広げる
        # （地図の縁の近くは急な岸、外の縁の近くはゆるい岸。まっすぐな壁の水路にしない）
        dc = distance_transform_edt(~chan)
        widen = np.maximum(0, EXIT_FLARE * u0 + 8 * noise)  # 負にしない（元の水路の上は必ず掘る）
        slope = 0.6 + 2.4 * (1 - u0)
        cap = sea_y - 3 + np.maximum(0, dc - widen) * slope
        Y = np.where(in_band & (t0 < 1), np.minimum(Y, np.round(cap)).astype(np.int32), Y)
        exit_zone = in_band & (t0 < 1) & (dc <= widen + 6)
    # 地図の川（map_water）はそのまま地表に水を置くので、満たす水と砂の対象から外す
    land = zone & ~(is_map & map_water[tz, tx])
    if protect is not None:  # 変えない範囲には水も砂も置かない
        land &= ~(is_map & protect[tz, tx])
    fill_sea = land & (Y < sea_y)
    fill_to = np.full((AH, AW), sea_y, np.int32)  # 満たす水の水面（帯の川は水辺へ向かって下がる）

    # 上流の川（水面より高い川が地図の縁で途切れる所）は、帯の中で一番近い水辺まで延ばす。
    # 水辺が見つからなければ、内側を下げる範囲で先細りにして終わらせる
    dry = np.zeros((AH, AW), bool)
    runs = _upstream_edge_runs(map_y, map_water, protect, sea_y)
    if runs:
        target = in_band & fill_sea & (t0 < 1)
        # 水たまりのような小さな水は行き先にしない
        from scipy.ndimage import label as _label

        tl, tn = _label(target)
        if tn:
            sizes = np.bincount(tl.ravel())
            big = sizes >= MIN_TARGET_WATER
            big[0] = False
            target = big[tl]
        failed = []
        for run in runs:
            ok = _extend_river(run, Y, fill_sea, fill_to, target, in_band & (t0 < 1), is_map,
                               map_x0 - ax0, map_z0 - az0, sea_y, noise)
            if not ok:
                failed.append(run)
        if failed:
            from scipy.ndimage import label

            lab, _ = label(map_water)
            ids = {int(lab[r["pz"], r["px"]]) for r in failed}
            comp = np.isin(lab, list(ids))[tz, tx]
            d_bank = distance_transform_edt(map_water)[tz, tx]
            # 川幅のまま直角に切らず、岸に近い列から先に水を抜いて先細りにする
            dry = zone & is_map & comp & (map_y[tz, tx] > sea_y) & (d_bank < t0 * SPRING_TAPER)
            if protect is not None:
                dry &= ~protect[tz, tx]
            land |= dry
    near = binary_dilation(fill_sea, iterations=3)
    sand = land & (fill_sea & (fill_to <= sea_y) | (near & (Y <= sea_y + 1)))
    # 出口の川: 地図の川は川床が土で岸が草なので、地図の縁の近くは同じにし、外へ行くほど砂に移す。
    # 境目はゆらぎでずらし、地図の縁に沿った直線で川床の色が切り替わらないようにする
    dirt = np.zeros((AH, AW), bool)
    if exit_zone.any():
        d_edge = np.maximum(np.maximum(map_x0 - wx, wx - mx1), np.maximum(map_z0 - wz, wz - mz1))
        keep_bed = exit_zone & (d_edge / BED_BLEND + 0.6 * noise <= 0.5)
        dirt = keep_bed & sand & fill_sea
        sand &= ~keep_bed

    info = {
        "area_x": [int(ax0), int(ax1)], "area_z": [int(az0), int(az1)],
        "band_wens": [int(bw), int(be), int(bn), int(bs)], "inner_wens": [int(iw), int(ie), int(i_n), int(i_s)],
        "band_columns": int(in_band.sum()), "inner_columns": int((zone & is_map).sum()),
        "unknown_seed_columns": int(unknown.sum()),
        "protected_columns": 0 if protect is None else int(protect.sum()),
        "dried_river_columns": int(dry.sum()), "upstream_rivers": len(runs),
        # 外の縁はシードの地表が分かっている列だけ（欠けがあれば上で止めている）
        "outer_edge_max_diff": int(np.abs(Y[outer & seed_known] - np.round(sg[outer & seed_known])).max())
        if (outer & seed_known).any() else 0,
    }
    m = zone
    return dict(x=wx[m], z=wz[m], y=Y[m], fill_sea=fill_sea[m], fill_to=fill_to[m], sand=sand[m], dirt=dirt[m],
                is_map=is_map[m], dry=dry[m]), info


def _upstream_edge_runs(map_y, map_water, protect, sea_y):
    """地図の縁で、水面より高い川がとぎれる所（縁に沿って続く水の列のまとまり）を返す。角は除く。"""
    H, W = map_y.shape
    runs = []
    sides = (("N", 0, None), ("S", H - 1, None), ("W", None, 0), ("E", None, W - 1))
    for side, r, c in sides:
        idx = np.arange(1, (W if r is not None else H) - 1)
        pz = np.full(idx.shape, r) if r is not None else idx
        px = idx if r is not None else np.full(idx.shape, c)
        on = map_water[pz, px] & (map_y[pz, px] > sea_y)
        if protect is not None:
            on &= ~protect[pz, px]
        k = 0
        while k < len(on):
            if not on[k]:
                k += 1
                continue
            j = k
            while j + 1 < len(on) and on[j + 1]:
                j += 1
            mid = (k + j) // 2
            runs.append({"side": side, "pz": int(pz[mid]), "px": int(px[mid]), "half": (j - k + 1) / 2,
                         "cells": (pz[k:j + 1], px[k:j + 1])})
            k = j + 1
    return runs


def _extend_river(run, Y, fill_sea, fill_to, target, allowed, is_map, mox, moz, sea_y, noise):
    """地図の縁でとぎれる川を、帯の中で一番近い水辺（target）まで延ばす。見つかれば Y と水を書き換えて True。

    mox, moz: 範囲の配列での地図の左上の位置。道筋は 4 ブロックごとのあらい格子で、低い所を通るように探す。
    水面は縁の川の水面から水辺の sea_y まで少しずつ下げ、川底は水面の 2 下、岸は水面より低くしない。
    """
    import heapq

    from scipy.ndimage import distance_transform_edt

    AH, AW = Y.shape
    dz, dx = {"N": (-1, 0), "S": (1, 0), "W": (0, -1), "E": (0, 1)}[run["side"]]
    sz, sx = moz + run["pz"] + dz, mox + run["px"] + dx  # 縁のすぐ外の帯の列
    cz, cx = run["cells"]
    s0 = int(np.median(Y[moz + cz, mox + cx]))  # 縁の川の水面（内側を下げたあとの高さ）
    F = 4
    gh, gw = (AH + F - 1) // F, (AW + F - 1) // F
    pad = lambda a, v: np.pad(a, ((0, gh * F - AH), (0, gw * F - AW)), constant_values=v)
    Yc = pad(Y.astype(np.float32), 1e6).reshape(gh, F, gw, F).mean(axis=(1, 3))
    Tc = pad(target, False).reshape(gh, F, gw, F).any(axis=(1, 3))
    Ac = pad(allowed & ~is_map, False).reshape(gh, F, gw, F).all(axis=(1, 3)) | Tc
    # ゆらぎで進みやすさを変え、道筋が少し蛇行するようにする（まっすぐな水路にしない）
    Nc = 1 + 0.8 * pad(noise, 0.0).reshape(gh, F, gw, F).mean(axis=(1, 3))
    start = (sz // F, sx // F)
    if not (0 <= start[0] < gh and 0 <= start[1] < gw):
        return False
    # ダイクストラ: 平らに進む 1、上るほど高くつき、川の水面より高い所はさらに高くつく
    dist = np.full((gh, gw), np.inf)
    prev = -np.ones((gh, gw, 2), np.int64)
    dist[start] = 0
    heap = [(0.0, start)]
    goal = None
    while heap:
        d, (z, x) = heapq.heappop(heap)
        if d > dist[z, x]:
            continue
        if Tc[z, x] and (z, x) != start:
            goal = (z, x)
            break
        for oz, ox in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            nz, nx = z + oz, x + ox
            if not (0 <= nz < gh and 0 <= nx < gw) or not Ac[nz, nx]:
                continue
            step = (1.414 if oz and ox else 1.0)
            climb = max(0.0, Yc[nz, nx] - Yc[z, x])
            above = max(0.0, Yc[nz, nx] - s0)
            nd = d + step * Nc[nz, nx] * (1 + 0.5 * climb + 0.05 * above)
            if nd < dist[nz, nx]:
                dist[nz, nx] = nd
                prev[nz, nx] = (z, x)
                heapq.heappush(heap, (nd, (nz, nx)))
    if goal is None:
        return False
    path = [goal]
    while path[-1] != start:
        path.append(tuple(prev[path[-1]]))
    path = path[::-1]
    # 細かい格子に線を引き、道筋に沿った水面の高さを付ける（縁の水面から水辺の sea_y へ下げる）
    pts = [(sz, sx)] + [(min(AH - 1, z * F + F // 2), min(AW - 1, x * F + F // 2)) for z, x in path[1:]]
    if len(pts) > 4:  # あらい格子の折れをならす（両端はそのまま）
        arr = np.array(pts, np.float64)
        k = 5
        sm = arr.copy()
        for i in range(1, len(arr) - 1):
            a, b = max(0, i - k // 2), min(len(arr), i + k // 2 + 1)
            sm[i] = arr[a:b].mean(axis=0)
        pts = [(int(round(z)), int(round(x))) for z, x in sm]
    line = np.zeros((AH, AW), bool)
    level = np.full((AH, AW), sea_y, np.int32)
    total = sum(np.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:])) or 1.0
    walked = 0.0
    for a, b in zip(pts, pts[1:]):
        n = int(max(abs(b[0] - a[0]), abs(b[1] - a[1]))) + 1
        seg = np.hypot(b[0] - a[0], b[1] - a[1])
        for i in range(n):
            f = i / max(n - 1, 1)
            z, x = int(round(a[0] + (b[0] - a[0]) * f)), int(round(a[1] + (b[1] - a[1]) * f))
            line[z, x] = True
            level[z, x] = int(np.floor(s0 - (s0 - sea_y) * (walked + seg * f) / total))
        walked += seg
    if s0 - sea_y > 0.9 * total:
        return False  # 落差が道のりに比べて大きすぎ、隣どうしの水面の差を 1 以内にできない
    d, (iz, ix) = distance_transform_edt(~line, return_indices=True)
    lvl = level[iz, ix]
    half = max(2.0, run["half"])
    ok = allowed & ~is_map
    chan = ok & (d <= half) & ~target
    # 水路の中で隣どうし（斜めも）の水面の差が 1 以内になるよう、高い方を下げてそろえる
    from scipy.ndimage import grey_erosion

    big = np.iinfo(np.int32).max // 2
    if chan.any():
        zi, xi = np.nonzero(chan)
        sl = (slice(max(zi.min() - 1, 0), zi.max() + 2), slice(max(xi.min() - 1, 0), xi.max() + 2))
        c = chan[sl]
        L = np.where(c, lvl[sl], big)
        for _ in range(200):
            L2 = np.where(c, np.minimum(L, grey_erosion(L, size=3) + 1), big)
            if np.array_equal(L2, L):
                break
            L = L2
        lvl = lvl.copy()
        lvl[sl] = np.where(c, L, lvl[sl])
    # 地図の縁で、地図の川の水面とつながっているか（差 1 以内）。つながらなければ延ばさない
    cz, cx = run["cells"]
    edge = np.zeros((AH, AW), bool)
    edge[np.clip(moz + cz + dz, 0, AH - 1), np.clip(mox + cx + dx, 0, AW - 1)] = True
    touch = edge & chan
    if not touch.any() or np.abs(lvl[touch] - s0).max() > 1:
        return False
    bank = ok & (d > half) & (d <= half + 2) & ~target
    valley = ok & (d > half + 2) & (d <= half + 2 + RIVER_VALLEY) & ~target
    Y[chan] = np.minimum(Y[chan], lvl[chan] - 2)
    # 岸は水面より低くせず（水があふれないように）、高すぎる所は水面+1 まで下げる（土手のように残さない）
    Y[bank] = np.clip(Y[bank], lvl[bank], lvl[bank] + 1)
    # 谷: 岸の近くは水面すれすれまで下げ、外へ行くほど下げる量を減らして、谷の外の縁で元の高さに戻す
    dv = d[valley] - half - 2
    excess = np.maximum(0, Y[valley] - (lvl[valley] + 1 + dv))
    f = np.clip(1 - dv / RIVER_VALLEY, 0, 1)
    f = f * f * (3 - 2 * f)
    Y[valley] = np.maximum(Y[valley] - np.round(excess * f).astype(np.int32), lvl[valley])
    fill_sea[chan] = True
    fill_to[chan] = lvl[chan]
    return True
