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

シードの地表は scripts/read_bedrock_surface.py で書き出した npz（ground, water_top, x0, z0）。
"""
import numpy as np

UNKNOWN = -999
CHUNK = 16
DELTA_SIGMA = 48  # 地図の中で足す「シードとの高さの差」をなめらかにする幅（ブロック）
RIVER_FADE = 48  # 水面の高さの川のまわりで、足す量を 0 から元へ戻す距離（ブロック）
PROTECT_FADE = 64  # 変えない範囲のまわりで、足す量を 0 から元へ戻す距離（ブロック）
EDGE_SIGMA = 24  # 帯の中で縁の高さを縁に沿ってなめらかにする幅（ブロック）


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

    返り値: dict(x, z, y, fill_sea, sand, is_map) … 移り変わりの範囲の列（1 次元配列。is_map は地図の中の列）、と情報の dict。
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
    delta = sg - base  # シードの地表と、地図（帯では縁を延ばした高さ）の差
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
        # 帯の中では、縁の高さを縁と垂直に延ばすと、起伏の多い縁では凸凹がそのまま筋になる。
        # 縁から離れるほど、縁に沿ってなめらかにした高さへ移す（地図の縁では元の高さ）。
        # base を変えた分は delta から引き、帯の外の縁ではシードの地表と一致させたままにする
        su = np.clip(u0 * 3, 0, 1)  # 帯の 3 分の 1 ほどで、なめらかな高さに移り終える
        su = su * su * (3 - 2 * su)
        base_s = np.where(is_map, base, (1 - su) * base + su * gaussian_filter(base, EDGE_SIGMA))
        delta = delta + (base - base_s)
        base = base_s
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
    Y = np.where(edge_exit & (t0 < 1), np.minimum(Y, sea_y - 3), Y)
    # 地図の川（map_water）はそのまま地表に水を置くので、満たす水と砂の対象から外す
    land = zone & ~(is_map & map_water[tz, tx])
    if protect is not None:  # 変えない範囲には水も砂も置かない
        land &= ~(is_map & protect[tz, tx])
    fill_sea = land & (Y < sea_y)
    near = binary_dilation(fill_sea, iterations=3)
    sand = land & (fill_sea | (near & (Y <= sea_y + 1)))

    info = {
        "area_x": [int(ax0), int(ax1)], "area_z": [int(az0), int(az1)],
        "band_wens": [int(bw), int(be), int(bn), int(bs)], "inner_wens": [int(iw), int(ie), int(i_n), int(i_s)],
        "band_columns": int(in_band.sum()), "inner_columns": int((zone & is_map).sum()),
        "unknown_seed_columns": int(unknown.sum()),
        "protected_columns": 0 if protect is None else int(protect.sum()),
        # 外の縁はシードの地表が分かっている列だけ（欠けがあれば上で止めている）
        "outer_edge_max_diff": int(np.abs(Y[outer & seed_known] - np.round(sg[outer & seed_known])).max())
        if (outer & seed_known).any() else 0,
    }
    m = zone
    return dict(x=wx[m], z=wz[m], y=Y[m], fill_sea=fill_sea[m], sand=sand[m], is_map=is_map[m]), info
