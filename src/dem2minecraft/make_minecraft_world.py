import os
import re
import glob
import json
import math
import rasterio
import numpy as np
import pandas as pd
from scipy.ndimage import zoom, gaussian_filter
from tqdm import tqdm

from grand_canyon.biome_config import CANYON_LAYERS_CONFIG, LayerConfig, FossilConfig


def _pixel_size_meters(src):
    """TIFFのピクセルサイズをメートルで返す"""
    if src.crs and src.crs.is_geographic:
        # 地理座標系（度）→メートルに変換
        center_lat = (src.bounds.top + src.bounds.bottom) / 2.0
        lat_rad = math.radians(center_lat)
        meter_per_deg_x = 111320.0 * math.cos(lat_rad)
        meter_per_deg_y = 110540.0
        px_m = abs(src.transform.a) * meter_per_deg_x
        py_m = abs(src.transform.e) * meter_per_deg_y
    else:
        # 投影座標系（メートル等）
        px_m = abs(src.transform.a)
        py_m = abs(src.transform.e)
    return px_m, py_m


def tiff_to_frame(tiff_file, output_folder, resample=True, meters_per_block=1.0, smooth=0.0, origin=None):
    """origin=(X, Z) を渡すと、左上の画素をそのブロック座標に置く（画素は 1 ブロックずつ整数でずらす）。
    省略時は従来どおり画像の中心を原点にする。"""
    with rasterio.open(tiff_file) as src:

        # 幅と高さを取得
        width, height = src.width, src.height
        print(f"width: {width}, height: {height}")

        # ピクセルサイズ（メートル）を計算
        px_m, py_m = _pixel_size_meters(src)
        print(f"Pixel size: {px_m:.2f}m x {py_m:.2f}m")

        # 数値標高データを取得
        data = src.read(1)

        # 1ブロックが meters_per_block メートルを表すようリサンプリング。
        # 拡大(>1)も縮小(<1)も同じ式で扱える。軸別に係数を掛けることで
        # 緯度経度由来の px_m≠py_m でも実メートルで正方ブロックになる。
        scale_x = px_m / meters_per_block
        scale_y = py_m / meters_per_block
        if resample and (abs(scale_x - 1.0) > 0.01 or abs(scale_y - 1.0) > 0.01):
            # 拡大はcubic、縮小はlinear（cubicは縮小時にリンギングが出やすい）
            order = 3 if (scale_x > 1.0 or scale_y > 1.0) else 1
            print(f"Resampling: {width}x{height} -> "
                  f"{int(width*scale_x)}x{int(height*scale_y)} "
                  f"(target {meters_per_block}m/block, order={order})")
            data = zoom(data, (scale_y, scale_x), order=order)
            height, width = data.shape
            print(f"Resampled size: {width}x{height}")

        # 標高をガウシアンで平滑化（sigma=ブロック単位）。階段状の段差を丸めて地形を滑らかに。
        if smooth and smooth > 0:
            print(f"Smoothing elevation: gaussian sigma={smooth} blocks")
            data = gaussian_filter(data, sigma=smooth)

        # 中心点のオフセットを計算
        offset_x = 0.5 if width % 2 == 0 else 0
        offset_y = -0.5 if height % 2 == 0 else 0

        center_x = width / 2.0 + offset_x
        center_y = height / 2.0 + offset_y

        # 各ピクセルの中心座標を取得
        y_indices, x_indices = np.indices(data.shape)

        # xmin, ymax はアフィン変換の左上の座標
        transform = src.transform
        xmin, ymax = transform * (0, 0)
        # xmax, ymin はアフィン変換の右下の座標
        xmax, ymin = transform * (src.width, src.height)

        print(f"{xmin=}, {xmax=}")
        print(f"{ymin=}, {ymax=}")

        # ピクセル座標と標高値を一次元化
        x_coords = x_indices.ravel()
        y_coords = y_indices.ravel()
        data = data.ravel()

        if origin is not None:
            x_coords = x_coords.astype(int) + int(origin[0])
            y_coords = y_coords.astype(int) + int(origin[1])
        else:
            # マイクラの基準にする中心の座標を引く
            x_coords = x_coords - center_x
            y_coords = y_coords - center_y

            # 小数点以下を排除
            x_coords = np.trunc(x_coords).astype(int)
            y_coords = np.trunc(y_coords).astype(int)
        data = np.trunc(data).astype(int)

        # マイクラのブロック座標からregion(.mca)のファイル名を取得
        region_x = (x_coords // 512).astype(int)
        region_z = (y_coords // 512).astype(int)

        # ベクトル化した文字列フォーマット操作を適用
        output_folder = os.path.join(output_folder, "region")
        os.makedirs(output_folder, exist_ok=True)
        region= [f"{output_folder}/r.{rx}.{rz}.mca"
                    for rx, rz in zip(region_x, region_z)]

        # データフレームを作成
        df = pd.DataFrame({
            "x": x_coords,
            "z": y_coords,
            "y": data,
            "region": region
        })
        return df


def antennas_to_blocks(tiff_file, antennas_csv, resample=True, meters_per_block=1.0, origin=None):
    """CSV(label,lon,lat) を地形と同じ中心化ロジックでブロック座標(x,z)へ変換。

    ``tiff_to_frame`` と同じ「リサンプル後グリッドの画素indexから画像中心を引く」
    式を再現する。DEMタイル範囲外（src.bounds外）の点はスキップして返す。
    戻り値: DataFrame[label, x, z]（重なりは含む。dedupeは呼び出し側）。
    """
    points = pd.read_csv(antennas_csv)
    with rasterio.open(tiff_file) as src:
        left, bottom, right, top = src.bounds
        px_m, py_m = _pixel_size_meters(src)
        scale_x = px_m / meters_per_block
        scale_y = py_m / meters_per_block
        if resample and (abs(scale_x - 1.0) > 0.01 or abs(scale_y - 1.0) > 0.01):
            # zoom の出力寸法に合わせる（scipy は round(n*zoom)）
            width = int(round(src.width * scale_x))
            height = int(round(src.height * scale_y))
        else:
            scale_x = scale_y = 1.0
            width, height = src.width, src.height

        offset_x = 0.5 if width % 2 == 0 else 0
        offset_y = -0.5 if height % 2 == 0 else 0
        center_x = width / 2.0 + offset_x
        center_y = height / 2.0 + offset_y

        t = src.transform  # a=lon/px, e=lat/px(負), c=左端lon, f=上端lat

    in_bounds = ((points["lon"] >= left) & (points["lon"] <= right) &
                 (points["lat"] >= bottom) & (points["lat"] <= top))
    n_out = int((~in_bounds).sum())
    pts = points[in_bounds].copy()

    col_orig = (pts["lon"] - t.c) / t.a
    row_orig = (pts["lat"] - t.f) / t.e          # t.e<0 のため (lat-上端)/負 = 正
    if origin is not None:  # tiff_to_frame(origin=...) と同じく、画素の番号に左上の座標を足す
        x = np.floor(col_orig * scale_x).astype(int) + int(origin[0])
        z = np.floor(row_orig * scale_y).astype(int) + int(origin[1])
    else:
        x = np.trunc(col_orig * scale_x - center_x).astype(int)
        z = np.trunc(row_orig * scale_y - center_y).astype(int)
    out = pd.DataFrame({"label": pts["label"].values, "x": x.values, "z": z.values})
    print(f"Antennas: {len(out)} mapped, {n_out} skipped (outside DEM tile)")
    return out

# ライブラリのインポート
import anvil
import random

# 3種類のブロックを定義
grass = anvil.Block("minecraft", "grass_block")
dirt = anvil.Block("minecraft", "dirt")
stone = anvil.Block("minecraft", "stone")
cobblestone = anvil.Block("minecraft", "cobblestone")
gray_concrete_powder = anvil.Block("minecraft", "gray_concrete_powder")
white_concrete = anvil.Block("minecraft", "white_concrete")
light_gray_concrete = anvil.Block("minecraft", "light_gray_concrete")
water_block = anvil.Block("minecraft", "water")
# 木（--trees）。葉は幹から離れても消えないよう persistent にする
TREE_KINDS = (
    (anvil.Block("minecraft", "oak_log", {"axis": "y"}), anvil.Block("minecraft", "oak_leaves", {"persistent": "true"})),
    (anvil.Block("minecraft", "birch_log", {"axis": "y"}),
     anvil.Block("minecraft", "birch_leaves", {"persistent": "true"})),
)
TREE_MARGIN = 3  # 葉が region の境で切れないよう、region の端からこの距離より内側にだけ木を置く

# 砂漠系バイオームの地表/地下ブロック
sand = anvil.Block("minecraft", "sand")
sandstone = anvil.Block("minecraft", "sandstone")
red_sand = anvil.Block("minecraft", "red_sand")
red_sandstone = anvil.Block("minecraft", "red_sandstone")
white_terracotta = anvil.Block("minecraft", "white_terracotta")
orange_terracotta = anvil.Block("minecraft", "orange_terracotta")

# biome名 -> (地表ブロック, 地下ブロック, 深部ブロック)。未登録（default等）は草/土/石。
SURFACE_PALETTE = {
    "desert": (sand, sandstone, white_terracotta),
    "red_desert": (red_sand, red_sandstone, orange_terracotta),
}

TNM_BLOCK = [
    anvil.Block("minecraft", "yellow_stained_glass"),
    anvil.Block("minecraft", "orange_stained_glass"),
    anvil.Block("minecraft", "red_stained_glass"),
    anvil.Block("minecraft", "purple_stained_glass"),
    anvil.Block("minecraft", "blue_stained_glass"),
    anvil.Block("minecraft", "cyan_stained_glass"),]

def coord_hash(x: int, y: int, z: int, seed: int = 0) -> int:
    """FNV-1a inspired hash for coordinate-based deterministic noise."""
    h = 2166136261 ^ seed
    h = ((h ^ (x & 0xFFFF)) * 16777619) & 0xFFFFFFFF
    h = ((h ^ (y & 0xFFFF)) * 16777619) & 0xFFFFFFFF
    h = ((h ^ (z & 0xFFFF)) * 16777619) & 0xFFFFFFFF
    h = ((h ^ ((x >> 16) & 0xFFFF)) * 16777619) & 0xFFFFFFFF
    return h


def temple_butte_present(x: int, z: int) -> bool:
    """30% of 12x12 patches have Temple Butte."""
    h = coord_hash(x // 12, 0, z // 12, seed=99)
    return (h % 100) < 30


def get_boundary_factor(y_within_layer: int, layer_thickness: int) -> float:
    """Returns 0.0 at center, up to 1.0 at edges (within 2 blocks)."""
    if layer_thickness <= 4:
        return 0.0
    dist_from_bottom = y_within_layer
    dist_from_top = layer_thickness - 1 - y_within_layer
    dist_from_edge = min(dist_from_bottom, dist_from_top)
    if dist_from_edge >= 2:
        return 0.0
    return 1.0 - dist_from_edge / 2.0


def _select_with_pattern(x: int, y: int, z: int, h: int, blocks: list, pattern: str, role: str) -> str:
    """Apply spatial patterns to select among blocks within a role."""
    if len(blocks) == 1:
        return blocks[0]

    if pattern == "horizontal_band":
        if role == "sub":
            band = (y // 4) % len(blocks)
        elif role == "accent":
            band = (y // 2) % len(blocks)
        else:
            band = h % len(blocks)
        return blocks[band]

    elif pattern == "veins":
        diagonal = (x + 2 * y + z) % (len(blocks) * 7)
        return blocks[diagonal % len(blocks)]

    elif pattern == "irregular":
        cell = coord_hash(x // 3, y // 3, z // 3, seed=42)
        return blocks[cell % len(blocks)]

    else:  # "default"
        return blocks[h % len(blocks)]


def select_canyon_block(x: int, y: int, z: int, layer: LayerConfig, boundary_factor: float) -> str:
    """Pick Main/Sub/Accent block based on hash threshold and pattern."""
    # --- 化石クラスター判定（最優先） ---
    for i, fossil in enumerate(layer.fossils):
        cx = x // fossil.cluster_size
        cy = y // fossil.cluster_size
        cz = z // fossil.cluster_size
        cell_h = coord_hash(cx, cy, cz, seed=700 + i)
        if (cell_h % 1000) < fossil.cluster_chance:
            block_h = coord_hash(x, y, z, seed=800 + i)
            if (block_h % 100) < fossil.fill_pct:
                return fossil.block

    h = coord_hash(x, y, z)
    threshold = h % 100

    # At boundaries, boost sub percentage for blending
    main_pct = layer.main_pct
    sub_pct = layer.sub_pct
    if boundary_factor > 0.0 and layer.sub_pct > 0:
        shift = int(15 * boundary_factor)
        main_pct = max(main_pct - shift, 10)
        sub_pct = sub_pct + shift

    if threshold < main_pct:
        return _select_with_pattern(x, y, z, h >> 8, layer.main, layer.pattern, "main")
    elif threshold < main_pct + sub_pct:
        return _select_with_pattern(x, y, z, h >> 8, layer.sub, layer.pattern, "sub")
    else:
        return _select_with_pattern(x, y, z, h >> 8, layer.accent, layer.pattern, "accent")


def build_canyon_layer_map(total_height: int, scale: float):
    """Returns (layer_map, scaled_thicknesses).

    layer_map: list of (layer_index, y_within_layer) for each Y offset.
    scaled_thicknesses: list of actual thicknesses per layer.
    """
    original_thicknesses = [layer.thickness for layer in CANYON_LAYERS_CONFIG]

    # Scale each layer directly using the terrain scale factor
    scaled = [max(1, round(t * scale)) for t in original_thicknesses]

    # Adjust topmost layer to fill remaining space
    diff = total_height - sum(scaled)
    if diff != 0:
        scaled[-1] = max(1, scaled[-1] + diff)

    layer_map = []
    for layer_idx, thickness in enumerate(scaled):
        for y_in_layer in range(max(thickness, 0)):
            layer_map.append((layer_idx, y_in_layer))

    return layer_map, scaled


# Pre-instantiate all unique Block objects for canyon layers
BLOCK_CACHE: dict[str, anvil.Block] = {}
for _layer in CANYON_LAYERS_CONFIG:
    _all_names = _layer.main + _layer.sub + _layer.accent
    for _fossil in _layer.fossils:
        _all_names.append(_fossil.block)
    for _name in _all_names:
        if _name not in BLOCK_CACHE:
            BLOCK_CACHE[_name] = anvil.Block("minecraft", _name)

# 3種類の草を定義
grass_plant = anvil.Block("minecraft", "grass")
tall_grass_l = anvil.Block("minecraft", "tall_grass", properties={"half": "lower"})
tall_grass_u = anvil.Block("minecraft", "tall_grass", properties={"half": "upper"})

# ブロックを設置する処理
def set_blocks(region, x, y, z, road_type=0, tnm_class=0, biome=None,
               canyon_layer_map=None, canyon_layer_thicknesses=None, road_block=None,
               pad_type=0, pad_block=None, mesh_type=0, mesh_block=None):

    # 道路ブロックは呼び出し側で差し替え可能（未指定なら従来のgray concrete powder）
    road_surface = road_block if road_block is not None else gray_concrete_powder
    # 舗装/造成面(滑走路・apron・construction等)。未指定なら砂岩
    pad_surface = pad_block if pad_block is not None else sandstone
    # アンテナ下のグラウンドプレーン(金網)。未指定なら light_gray_concrete
    mesh_surface = mesh_block if mesh_block is not None else light_gray_concrete

    height_limit = anvil.world_height.WORLD_MAX_Y
    height = np.clip(y, -64, height_limit)
    height = int(height)

    if biome == "canyon":
        tb_present = temple_butte_present(x, z)
        for i in range(-64, height):
            if -64 <= i < -62:
                region.set_block(anvil.Block("minecraft", "bedrock"), x, i, z)
            else:
                idx = (i + 64) % len(canyon_layer_map)
                layer_idx, y_in_layer = canyon_layer_map[idx]
                layer = CANYON_LAYERS_CONFIG[layer_idx]
                # Handle Temple Butte absence
                if layer.discontinuous and not tb_present:
                    layer_idx = layer_idx - 1
                    layer = CANYON_LAYERS_CONFIG[layer_idx]
                    y_in_layer = canyon_layer_thicknesses[layer_idx] - 1
                boundary = get_boundary_factor(y_in_layer, canyon_layer_thicknesses[layer_idx])
                block_name = select_canyon_block(x, i, z, layer, boundary)
                region.set_block(BLOCK_CACHE[block_name], x, i, z)
        # 地表面
        if road_type and road_type > 200:
            region.set_block(road_surface, x, height, z)
        elif road_type and road_type > 100:
            region.set_block(cobblestone, x, height, z)
        else:
            idx = (height + 64) % len(canyon_layer_map)
            layer_idx, y_in_layer = canyon_layer_map[idx]
            layer = CANYON_LAYERS_CONFIG[layer_idx]
            if layer.discontinuous and not tb_present:
                layer_idx = layer_idx - 1
                layer = CANYON_LAYERS_CONFIG[layer_idx]
                y_in_layer = canyon_layer_thicknesses[layer_idx] - 1
            boundary = get_boundary_factor(y_in_layer, canyon_layer_thicknesses[layer_idx])
            block_name = select_canyon_block(x, height, z, layer, boundary)
            region.set_block(BLOCK_CACHE[block_name], x, height, z)
    else:
        # 地表/地下/深部ブロックをバイオームで切替（desert=砂/砂岩/茶テラコ, red_desert=赤砂/赤砂岩/茶テラコ）。
        # 未登録（default等）は従来どおり草ブロック/土/石。
        surface_block, subsurface_block, deep_block = SURFACE_PALETTE.get(biome, (grass, dirt, stone))

        # 5%の確率で草を生やす
        # if random.random() > 0.95 and y < 319:
        #    region.set_block(random.choice([grass_plant, tall_grass_l, tall_grass_u]), x, y + 1, z)

        # ブロックのレイヤーを設置する。ブロック設置ができない範囲はbreakで抜ける
        for i in range(-64, height-3):

            ##-62以下は岩盤ブロック
            if -64 <= i < -62:
                bedrock = anvil.Block("minecraft", "bedrock")
                region.set_block(bedrock, x, i, z)
            else:
                region.set_block(deep_block, x, i, z)

        for i in range(max(-64, height-3), height):
            region.set_block(subsurface_block, x, i, z)

        if mesh_type and mesh_type > 200:
            ## アンテナ下のグラウンドプレーン(金網)。道路/padより優先。--mesh-blockで差替可
            region.set_block(mesh_surface, x, height, z)
        elif road_type and road_type > 200:
            ## 道路ブロック（既定gray concrete powder、--road-blockで差替可）
            region.set_block(road_surface, x, height, z)
        elif road_type and road_type > 100:
            region.set_block(cobblestone, x, height, z)
        elif pad_type and pad_type > 200:
            ## 舗装/造成面（滑走路・apron・construction）。既定砂岩、--pad-blockで差替可
            region.set_block(pad_surface, x, height, z)
        elif tnm_class > 0:
            ## 津波の高さを設定
            region.set_block(TNM_BLOCK[tnm_class], x, height, z)
        else:
            region.set_block(surface_block, x, height, z)
    

def _atomic_write_json(path, obj):
    """Write JSON to a temp file then os.replace into place (atomic on same fs)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


# ---- region build worker (top-level so multiprocessing 'spawn' can pickle it) ----
# Read-only shared context, populated per worker via Pool initializer (or directly
# in the serial path). Avoids re-pickling the layer maps for every region.
_RCTX = {}


def _worker_init(ctx):
    global _RCTX
    _RCTX = ctx
    # spawn re-imports this module, resetting WORLD_MAX_Y to the vanilla default,
    # so every worker process must restore the active ceiling before building.
    anvil.set_world_height(ctx["active_max_y"])


def _build_one_region(task):
    """Build and atomically save a single region. Returns (status, region_path)."""
    region_path, rx, ry, cols, resume = task

    if resume and os.path.exists(region_path) and os.path.getsize(region_path) > 0:
        return ("skipped", region_path)

    ctx = _RCTX
    min_value = ctx["min_value"]
    scale = ctx["scale"]
    biome = ctx["biome"]
    water_level_y = ctx["water_level_y"]
    canyon_layer_map = ctx["canyon_layer_map"]
    canyon_layer_thicknesses = ctx["canyon_layer_thicknesses"]

    antenna_markers = ctx.get("antenna_markers")  # {region_path: [(x, z, surfaceY, block_name), ...]}
    road_block_name = ctx.get("road_block_name")
    road_block_obj = anvil.Block("minecraft", road_block_name) if road_block_name else None
    pad_block_name = ctx.get("pad_block_name")
    pad_block_obj = anvil.Block("minecraft", pad_block_name) if pad_block_name else None
    mesh_block_name = ctx.get("mesh_block_name")
    mesh_block_obj = anvil.Block("minecraft", mesh_block_name) if mesh_block_name else None

    region = anvil.EmptyRegion(rx, ry)
    if "ymc" in cols:  # 外周の帯を作ったときは、地図の列も帯の列も Y を計算済み
        y = cols["ymc"].astype(int)
    else:
        y = ((cols["y"] - min_value) * scale - 60).astype(int)
    y_original = cols["y"]
    n = len(y)
    fill_sea = cols.get("fill_sea", np.zeros(n, bool))
    sand_top = cols.get("sand", np.zeros(n, bool))
    dirt_bed = cols.get("dirt", np.zeros(n, bool))
    sea_y = ctx.get("sea_y")
    fill_to = cols.get("fill_to", np.full(n, sea_y if sea_y is not None else 0))
    tree_cols = cols.get("tree", np.zeros(n, bool))
    seabed = anvil.Block("minecraft", ctx["seabed_block"]) if ctx.get("seabed_block") else None
    tree_seed = ctx.get("tree_seed", 1)

    for xi, yi, zi, road_typei, bh, water, tnm, pad, mesh, y_orig, fill_i, sand_i, dirt_i, fill_to_i, tree_i in zip(
            cols["x"], y, cols["z"], cols["road"], cols["bldg"], cols["water"], cols["tnm"],
            cols["pad"], cols["mesh"], y_original, fill_sea, sand_top, dirt_bed, fill_to, tree_cols):
        set_blocks(region, xi, yi, zi, road_typei, tnm, biome=biome,
                   canyon_layer_map=canyon_layer_map,
                   canyon_layer_thicknesses=canyon_layer_thicknesses,
                   road_block=road_block_obj, pad_type=pad, pad_block=pad_block_obj,
                   mesh_type=mesh, mesh_block=mesh_block_obj)

        if bh > 0:
            for i in range(int((bh - y_orig) * scale)):
                region.set_if_inside(white_concrete, xi, yi + i, zi)
        elif water > 0:
            for i in range(3):  ## 水深3
                region.set_if_inside(water_block, xi, yi - i, zi)
        elif water_level_y is not None and yi < water_level_y:
            if seabed is not None:  # 水の底（--seabed-block）
                for i in range(3):
                    region.set_if_inside(seabed, xi, yi - i, zi)
            for wy in range(yi + 1, water_level_y + 1):
                region.set_if_inside(water_block, xi, wy, zi)

        # 外周の帯: 岸と水底は砂、水面より低い所は水面まで水
        if sand_i:
            for i in range(3):
                region.set_if_inside(sand, xi, yi - i, zi)
        elif dirt_i:  # 出口の川の地図の縁の近く: 地図の川と同じ土の川床
            for i in range(3):
                region.set_if_inside(dirt, xi, yi - i, zi)
        if fill_i:  # 水面は列ごと（帯の川は水辺へ向かって下がる。ほかは sea_y）
            for wy in range(yi + 1, int(fill_to_i) + 1):
                region.set_if_inside(water_block, xi, wy, zi)
        if tree_i:
            with np.errstate(over="ignore"):
                th = int(tree_hash(int(xi), int(zi), tree_seed + 7919))
            _place_tree(region, int(xi), int(yi), int(zi), th)

    # アンテナ位置マーカー: 地表ブロックを光るブロックで置換（1ブロック）
    if antenna_markers:
        marker_cache = {}
        for mx, mz, my, blk in antenna_markers.get(region_path, ()):  # noqa: E741
            marker = marker_cache.setdefault(blk, anvil.Block("minecraft", blk))
            region.set_if_inside(marker, mx, my, mz)

    # atomic save: write temp then rename, so an interrupted run never leaves a
    # half-written region that --resume would mistake for complete.
    tmp_path = region_path + ".tmp"
    region.save(tmp_path)
    os.replace(tmp_path, region_path)
    return ("done", region_path)


def write_extended_height_datapack(output_folder, min_y, height, logical_height, pack_format=12):
    """Write a datapack that overrides ``minecraft:overworld`` with extended height.

    Creates ``<output>/datapacks/extended_height/`` with a ``pack.mcmeta`` and a
    ``data/minecraft/dimension_type/overworld.json`` carrying the raised
    ``min_y``/``height``/``logical_height``. The world must be created with this
    datapack enabled for Minecraft to accept blocks above the vanilla ceiling.
    """
    base = os.path.join(output_folder, "datapacks", "extended_height")
    dim_dir = os.path.join(base, "data", "minecraft", "dimension_type")
    os.makedirs(dim_dir, exist_ok=True)

    mcmeta = {
        "pack": {
            "pack_format": pack_format,
            "description": "Extended world height (1:1 terrain)",
        }
    }
    _atomic_write_json(os.path.join(base, "pack.mcmeta"), mcmeta)

    # Vanilla overworld dimension_type with only the height fields raised.
    overworld = {
        "ultrawarm": False,
        "natural": True,
        "coordinate_scale": 1.0,
        "has_skylight": True,
        "has_ceiling": False,
        "ambient_light": 0.0,
        "monster_spawn_light_level": {
            "type": "minecraft:uniform",
            "value": {"min_inclusive": 0, "max_inclusive": 7},
        },
        "monster_spawn_block_light_limit": 0,
        "piglin_safe": False,
        "bed_works": True,
        "respawn_anchor_works": False,
        "has_raids": True,
        "logical_height": logical_height,
        "min_y": min_y,
        "height": height,
        "infiniburn": "#minecraft:infiniburn_overworld",
        "effects": "minecraft:overworld",
    }
    _atomic_write_json(os.path.join(dim_dir, "overworld.json"), overworld)

    print(f"Wrote extended-height datapack: {base}")
    print("  To use: create a NEW world with this datapack enabled "
          "(World > Data Packs, or place the 'datapacks' folder in the world before first load),")
    print("  then copy the generated 'region' folder into that world.")


def tree_hash(x, z, seed):
    """木の位置と形を決めるハッシュ（0..2^32-1）。coord_hash は x が負のとき z が隣どうしでほぼ同じ値になり、
    木が一列に並んでしまうので、よく混ざる murmur3 の仕上げの式を使う。x, z は int か int の配列。"""
    m64 = (1 << 64) - 1
    v = (np.asarray(x, dtype=np.int64).astype(np.uint64) * np.uint64(0x9E3779B97F4A7C15)
         ^ np.asarray(z, dtype=np.int64).astype(np.uint64) * np.uint64(0xC2B2AE3D27D4EB4F)
         ^ np.uint64((seed * 0x165667B19E3779F9) & m64))
    v ^= v >> np.uint64(33)
    v *= np.uint64(0xFF51AFD7ED558CCD)
    v ^= v >> np.uint64(33)
    v *= np.uint64(0xC4CEB9FE1A85EC53)
    v ^= v >> np.uint64(33)
    return (v >> np.uint64(32)).astype(np.uint64)


def _mark_trees(df, y, density, seed, water_level_y):
    """木を置く列に印を付ける（bool 配列）。草の地表で、平らで、水・道・建物・変えない範囲から離れた所に、
    座標のハッシュで決めた割合 density だけ置く。葉が region の境で切れない所に限る。"""
    from scipy.ndimage import binary_dilation, maximum_filter, minimum_filter

    xs, zs = df["x"].to_numpy(), df["z"].to_numpy()
    x0, z0 = int(xs.min()), int(zs.min())
    W, H = int(xs.max()) - x0 + 1, int(zs.max()) - z0 + 1
    gy = np.full((H, W), -10_000, np.int64)
    gy[zs - z0, xs - x0] = y

    def col(name, default):
        return df[name].fillna(default).to_numpy() if name in df else np.full(len(df), default)

    blocked = (col("water", -1) > 0) | (col("road", 0) > 100) | (col("bldg", -1) > 0) | (col("tnm", -1) > 0) \
        | (col("pad", -1) > 200) | (col("mesh", -1) > 200) | col("fill_sea", False).astype(bool) \
        | col("sand", False).astype(bool)
    wet_rows = (col("water", -1) > 0) | col("fill_sea", False).astype(bool)
    if water_level_y is not None:
        blocked |= y <= water_level_y  # 水面と同じ高さの平地にも置かない
        wet_rows |= y < water_level_y  # --water-level で満たす列も水として扱う
    gb = np.ones((H, W), bool)
    gb[zs - z0, xs - x0] = blocked
    wet = np.zeros((H, W), bool)
    wet[zs - z0, xs - x0] = wet_rows
    near_wet = binary_dilation(wet, iterations=3)
    # 変えない範囲には幹も葉も入れない（葉は幹から 2 列まで広がるので、範囲から 2 列以内にも置かない）
    prot = np.zeros((H, W), bool)
    prot[zs - z0, xs - x0] = col("protect", 0) != 0
    if prot.any():
        gb |= binary_dilation(prot, iterations=2, structure=np.ones((3, 3), bool))
    flat = (maximum_filter(gy, size=3) - minimum_filter(gy, size=3)) <= 2
    ok = ~gb & ~near_wet & flat
    with np.errstate(over="ignore"):
        h = tree_hash(xs, zs, seed)
    pick = (h.astype(np.float64) / 2**32) < density
    lx, lz = np.mod(xs, 512), np.mod(zs, 512)
    inside = (lx >= TREE_MARGIN) & (lx <= 511 - TREE_MARGIN) & (lz >= TREE_MARGIN) & (lz <= 511 - TREE_MARGIN)
    return ok[zs - z0, xs - x0] & pick & inside & (y < anvil.world_height.WORLD_MAX_Y - 10)


def _place_tree(region, x, y, z, h):
    """(x, y, z) の地表の上に、幹の高さ 4〜6 の木を置く。種類と形は座標のハッシュで決める。"""
    log, leaves = TREE_KINDS[1] if (h >> 3) % 4 == 0 else TREE_KINDS[0]  # 4 本に 1 本は白樺
    trunk = 4 + (h >> 8) % 3
    top = y + trunk
    for dy, r in ((-2, 2), (-1, 2), (0, 1), (1, 1)):
        for ox in range(-r, r + 1):
            for oz in range(-r, r + 1):
                if r == 2 and abs(ox) == 2 and abs(oz) == 2 and ((h >> (ox + oz + 12)) & 1):
                    continue  # 角を一部欠いて丸く見せる
                if dy == 1 and abs(ox) == 1 and abs(oz) == 1:
                    continue
                region.set_if_inside(leaves, x + ox, top + dy, z + oz)
    for k in range(1, trunk + 1):
        region.set_if_inside(log, x, y + k, z)


def _add_seam_band(df, min_value, scale, seam):
    """地図のまわりに外周の帯の列を足す（seam.py）。全行に計算済みの Y（ymc）と、帯の水・砂の印を付ける。"""
    import seam as seam_mod

    ymc = ((df["y"] - min_value) * scale - 60).astype(int).to_numpy()
    xs, zs = df["x"].to_numpy(), df["z"].to_numpy()
    x0, z0 = int(xs.min()), int(zs.min())
    W, H = int(xs.max()) - x0 + 1, int(zs.max()) - z0 + 1
    if len(df) != W * H or df.duplicated(subset=["x", "z"]).any():
        raise ValueError("外周の帯は、地図が欠けや重なりのない長方形のときだけ作れます（--origin を指定してください）")
    map_y = np.zeros((H, W), np.int32)
    map_y[zs - z0, xs - x0] = ymc
    map_water = np.zeros((H, W), bool)
    map_water[zs - z0, xs - x0] = df["water"].fillna(-1).to_numpy() > 0
    map_protect = None
    if "protect" in df:
        map_protect = np.zeros((H, W), bool)
        map_protect[zs - z0, xs - x0] = df["protect"].fillna(0).to_numpy() != 0

    band, info = seam_mod.build_band(map_y, map_water, x0, z0, seam["seed"], seam["band"],
                                     warp=seam["warp"], noise_seed=seam["noise_seed"], sea_y=seam["sea_y"],
                                     inner=seam.get("inner", 0), protect=map_protect)
    print(f"Seam band: {info}")
    # 地図の縁の内側の列は、高さと水・砂の印を書き換える
    fill_grid = np.zeros((H, W), bool)
    sand_grid = np.zeros((H, W), bool)
    dirt_grid = np.zeros((H, W), bool)
    im = band["is_map"]
    mz, mx = band["z"][im] - z0, band["x"][im] - x0
    map_y[mz, mx] = band["y"][im]
    fill_grid[mz, mx] = band["fill_sea"][im]
    sand_grid[mz, mx] = band["sand"][im]
    dirt_grid[mz, mx] = band["dirt"][im]
    dry_grid = np.zeros((H, W), bool)
    dry_grid[mz, mx] = band["dry"][im]
    fill_to_grid = np.full((H, W), int(seam["sea_y"]), np.int32)
    fill_to_grid[mz, mx] = band["fill_to"][im]
    df = df.assign(ymc=map_y[zs - z0, xs - x0], fill_sea=fill_grid[zs - z0, xs - x0],
                   sand=sand_grid[zs - z0, xs - x0], dirt=dirt_grid[zs - z0, xs - x0],
                   fill_to=fill_to_grid[zs - z0, xs - x0])
    dried = dry_grid[zs - z0, xs - x0]
    if dried.any():  # 水を抜いた上流の川（内側を下げる範囲に入った所）は、水のない地面にする
        df.loc[dried, "water"] = -1
    region_dir = os.path.dirname(df["region"].iloc[0])
    bx, bz = band["x"][~im], band["z"][~im]
    band_df = pd.DataFrame({
        "x": bx, "z": bz, "y": np.nan,
        "region": [f"{region_dir}/r.{rx}.{rz}.mca" for rx, rz in zip(bx // 512, bz // 512)],
        "road": np.nan, "bldg": -1, "water": -1, "tnm": -1, "pad": -1, "mesh": -1,
        "ymc": band["y"][~im], "fill_sea": band["fill_sea"][~im], "sand": band["sand"][~im],
        "dirt": band["dirt"][~im], "fill_to": band["fill_to"][~im],
    })
    return pd.concat([df, band_df], ignore_index=True)


def df_to_map(df, road_df=None, bldg_df=None, df_water=None, df_tnm=None, scale=None, biome=None, water_level=None,
              extend_height=False, max_height=None, datapack_format=12, output_folder=None, resume=False, jobs=None,
              antennas=None, road_block="gray_concrete_powder",
              pad_df=None, pad_block="smooth_sandstone",
              mesh_df=None, mesh_block="light_gray_concrete",
              anchor=None, seam=None, origin=None, protect_df=None, seabed_block=None, trees=0.0, tree_seed=1):

    # 0より大きい値の最小値を取得
    min_value = df[df['y'] > 0]['y'].min()
    max_value = df['y'].max()
    print(f"min: {min_value}, max: {max_value}")

    elevation_range = max_value - min_value
    mc_height_available = 379  # -60 to 319

    if scale is None:
        if elevation_range > mc_height_available:
            scale = mc_height_available / elevation_range
            print(f"Auto-scaling: {elevation_range}m -> {mc_height_available} blocks (factor: {scale:.4f})")
        else:
            scale = 1.0
    else:
        print(f"Manual scale: {scale}")

    if anchor is not None:
        # 標高 anchor_value が Y=anchor_y に来るよう、Y = (v - min_value) * scale - 60 の min_value を決める
        anchor_value, anchor_y = anchor
        min_value = anchor_value - (anchor_y + 60) / scale
        print(f"Anchor: elevation {anchor_value} -> MC Y={anchor_y} "
              f"(min {df['y'].min()} -> Y={int((df['y'].min() - min_value) * scale - 60)}, "
              f"max {max_value} -> Y={int((max_value - min_value) * scale - 60)})")

    # 地形の最高 Y（マッピング後）。バニラ上限(319)を超えるなら高さ拡張が必要
    required_max_y = int(math.ceil((max_value - min_value) * scale - 60))
    min_y = anvil.world_height.WORLD_MIN_Y

    if extend_height:
        # 拡張高さの region はバニラでは読めない。datapack を必ず同梱するため出力先は必須。
        if output_folder is None:
            raise ValueError("extend_height requires output_folder so the matching "
                             "dimension datapack can be written alongside the regions")
        # 高さ制限撤廃モード: 既定は構造的上限(2031)まで確保し、地形上に建築余裕を残す
        requested_max_y = anvil.world_height.ABSOLUTE_MAX_Y if max_height is None else int(max_height)
        if requested_max_y < required_max_y:
            raise ValueError(
                f"--max-height ({requested_max_y}) is below the terrain top Y ({required_max_y}); "
                "raise --max-height or lower --scale")
        if requested_max_y > anvil.world_height.ABSOLUTE_MAX_Y:
            raise ValueError(
                f"--max-height ({requested_max_y}) exceeds the structural limit "
                f"{anvil.world_height.ABSOLUTE_MAX_Y}")
        # datapack の height は 16 の倍数。天井を section 境界へ正規化し、effective ceiling
        # (min_y+height-1) を writer・ログ・datapack 共通の唯一の上限とする。
        height = ((requested_max_y - min_y) // 16 + 1) * 16
        logical_height = height
        world_max_y = min_y + height - 1
        anvil.set_world_height(world_max_y)
        # datapack はここでは書かず、resume の整合性検証に通ってから書き出す（下記）。
        datapack_params = (min_y, height, logical_height)
        print(f"Extended height ON: floor Y={min_y}, ceiling Y={world_max_y} "
              f"(datapack height={height}, sections={anvil.world_height.SECTION_COUNT})")
        print(f"Terrain top ~Y={required_max_y}, build headroom ~{world_max_y - required_max_y} blocks")
    else:
        datapack_params = None
        # 通常（バニラ）モード: 直前の拡張実行の状態が同一プロセスに残らないよう毎回リセット
        anvil.set_world_height(anvil.world_height.VANILLA_MAX_Y)
        if required_max_y > anvil.world_height.WORLD_MAX_Y:
            print(f"[WARN] Terrain top Y={required_max_y} exceeds the vanilla limit "
                  f"{anvil.world_height.WORLD_MAX_Y}; everything above will be clipped flat.")
            print("       Pass --extend-height to remove the limit, or lower --scale.")

    # yが0の行に64を加算（高さの基準を指定したときは 0 も実際の標高として扱う）
    if anchor is None:
        df['y'] = df['y'].replace(0, min_value)
    # df.mask(df["y"] == 0, min_value, inplace=True)

    if road_df is not None:
        road_df = road_df.rename(columns={'y': 'road'})
        df = pd.merge(df, road_df[['x', 'z', 'road']], on=['x', 'z'], how='left')
    else:
        df['road'] = None

    if bldg_df is not None:
        bldg_df = bldg_df.rename(columns={'y': 'bldg'})
        df = pd.merge(df, bldg_df[['x', 'z', 'bldg']], on=['x', 'z'], how='left')
    else:
        df['bldg'] = -1

    if df_water is not None:
        df_water = df_water.rename(columns={'y': 'water'})
        df = pd.merge(df, df_water[['x', 'z', 'water']], on=['x', 'z'], how='left')
    else:
        df['water'] = -1

    if df_tnm is not None:
        df_tnm = df_tnm.rename(columns={'y': 'tnm'})
        df = pd.merge(df, df_tnm[['x', 'z', 'tnm']], on=['x', 'z'], how='left')
    else:
        df['tnm'] = -1

    if pad_df is not None:
        pad_df = pad_df.rename(columns={'y': 'pad'})
        df = pd.merge(df, pad_df[['x', 'z', 'pad']], on=['x', 'z'], how='left')
    else:
        df['pad'] = -1

    if mesh_df is not None:
        mesh_df = mesh_df.rename(columns={'y': 'mesh'})
        df = pd.merge(df, mesh_df[['x', 'z', 'mesh']], on=['x', 'z'], how='left')
    else:
        df['mesh'] = -1

    if seam is not None:
        if protect_df is not None:
            df = pd.merge(df, protect_df.rename(columns={'y': 'protect'})[['x', 'z', 'protect']],
                          on=['x', 'z'], how='left')
        df = _add_seam_band(df, min_value, scale, seam)

    # 水位のMinecraft Y座標（木の印に使うので先に求める。下でも同じ式で求めている）
    _wl_y = None if water_level is None else int(np.clip(int((water_level - min_value) * scale - 60),
                                                          anvil.world_height.WORLD_MIN_Y,
                                                          anvil.world_height.WORLD_MAX_Y))
    if trees and trees > 0:
        ys = df["ymc"].to_numpy() if "ymc" in df else ((df["y"] - min_value) * scale - 60).astype(int).to_numpy()
        df = df.assign(tree=_mark_trees(df, ys, trees, tree_seed, _wl_y))
        print(f"Trees: {int(df['tree'].sum())} (density {trees})")

    # Canyon レイヤーマップをスケール適用後の高さで生成
    canyon_layer_map = None
    canyon_layer_thicknesses = None
    if biome == "canyon":
        total_height = int((max_value - min_value) * scale) + 5
        canyon_layer_map, canyon_layer_thicknesses = build_canyon_layer_map(total_height, scale=scale)

        print("=== Canyon Layer Elevations ===")
        print(f" {'#':>2} {'Name':<20} {'Y_start':>7} {'Y_end':>7} {'Thickness':>9}")
        y_cursor = -60
        for i, layer in enumerate(CANYON_LAYERS_CONFIG):
            t = canyon_layer_thicknesses[i]
            y_end = y_cursor + t - 1
            print(f" {i:>2} {layer.name:<20} {y_cursor:>7} {y_end:>7} {t:>9}")
            y_cursor += t
        print("================================")

    # 水位のMinecraft Y座標を計算
    water_level_y = None
    if water_level is not None:
        water_level_y = int((water_level - min_value) * scale - 60)
        water_level_y = int(np.clip(water_level_y, anvil.world_height.WORLD_MIN_Y, anvil.world_height.WORLD_MAX_Y))
        print(f"Water level: {water_level}m -> MC Y={water_level_y}")

    # regionごとにグループ分け
    print("Grouping by region...")
    grouped = df.groupby(["region"])
    n_regions = df["region"].nunique()

    # --- 成果物の書き出し前に resume 整合性を検証する（datapack/region/manifest より先） ---
    # 生成設定の manifest。--resume 時に設定が一致しない出力への追記（混在ワールド）を防ぐ。
    manifest = {
        "scale": float(scale),
        "biome": biome,
        "extend_height": bool(extend_height),
        "world_max_y": int(anvil.world_height.WORLD_MAX_Y),
        "water_level": None if water_level is None else float(water_level),
    }
    # 新しい指定は、使ったときだけ記録する（以前の出力の manifest と比べられるように）
    if origin is not None:
        manifest["origin"] = [int(origin[0]), int(origin[1])]
    if anchor is not None:
        manifest["anchor"] = [float(anchor[0]), int(anchor[1])]
    if seam is not None:
        manifest["seam"] = {k: (str(v) if k == "seed" else v) for k, v in seam.items()}
    if seabed_block:
        manifest["seabed_block"] = seabed_block
    if trees and trees > 0:
        manifest["trees"] = [float(trees), int(tree_seed)]
    manifest_path = None
    if output_folder is not None:
        region_dir = os.path.join(output_folder, "region")
        manifest_path = os.path.join(region_dir, "gen_manifest.json")
        if resume:
            if os.path.exists(manifest_path):
                with open(manifest_path) as f:
                    prev = json.load(f)
                if prev != manifest:
                    raise ValueError(
                        "--resume parameters differ from the existing output "
                        f"({prev} != {manifest}); use a fresh --output instead")
            elif glob.glob(os.path.join(region_dir, "r.*.mca")):
                # manifest 無しの既存 region は設定不明 → 混在を防ぐため再開を拒否
                raise ValueError(
                    "--resume found existing regions but no gen_manifest.json (unknown "
                    "config); use a fresh --output or remove the old regions")

        # 検証通過後にのみ書き出す。datapack→manifest の順（どちらも atomic）。
        if datapack_params is not None:
            write_extended_height_datapack(output_folder, *datapack_params, datapack_format)
        _atomic_write_json(manifest_path, manifest)

    # 各 region は一時ファイルへ書いてから atomic rename で確定（=途中保存・中断耐性）。
    # --resume 指定時は、確定済みの region をスキップして続きから生成する。
    active_max_y = anvil.world_height.WORLD_MAX_Y

    def _iter_tasks():
        for _name, group in grouped:
            region_path = _name[0]
            m = re.search(r"r\.(-?\d+)\.(-?\d+)\.mca", region_path)
            rx, ry = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
            cols = {
                "x": group["x"].to_numpy(),
                "y": group["y"].to_numpy(),
                "z": group["z"].to_numpy(),
                "road": group["road"].to_numpy(),
                "bldg": group["bldg"].to_numpy(),
                "water": group["water"].to_numpy(),
                "tnm": group["tnm"].to_numpy(),
                "pad": group["pad"].to_numpy(),
                "mesh": group["mesh"].to_numpy(),
            }
            for k in ("ymc", "fill_sea", "sand", "dirt", "fill_to", "tree"):  # 外周の帯や木を作ったときだけある列
                if k in group:
                    cols[k] = group[k].to_numpy()
            yield (region_path, rx, ry, cols, resume)

    # アンテナマーカー: (x,z)を地形dfに突き合わせて標高→地表Yを求め、region毎にまとめる。
    # antennas は [(DataFrame[label,x,z], block_name, dy), ...]（セットごとに別ブロック・
    # dy=0で地表ブロックを置換、dy=1で地表の上に設置）
    antenna_markers = None
    if antennas:
        antenna_markers = {}
        for adf, block_name, dy in antennas:
            if adf is None or len(adf) == 0:
                continue
            a = adf.drop_duplicates(subset=["x", "z"]).merge(
                df[["x", "z", "y", "region"]], on=["x", "z"], how="inner")
            a["my"] = ((a["y"] - min_value) * scale - 60).astype(int) + int(dy)
            for region_path, mx, mz, my in zip(a["region"], a["x"], a["z"], a["my"]):
                antenna_markers.setdefault(region_path, []).append(
                    (int(mx), int(mz), int(my), block_name))
            print(f"Antenna markers: {len(a)} blocks ({block_name}, dy={dy})")

    ctx = {
        "min_value": min_value, "scale": scale, "biome": biome,
        "water_level_y": water_level_y,
        "canyon_layer_map": canyon_layer_map,
        "canyon_layer_thicknesses": canyon_layer_thicknesses,
        "active_max_y": active_max_y,
        "antenna_markers": antenna_markers,
        "road_block_name": road_block,
        "pad_block_name": pad_block,
        "mesh_block_name": mesh_block,
        "sea_y": None if seam is None else int(seam["sea_y"]),
        "seabed_block": seabed_block,
        "tree_seed": int(tree_seed),
    }

    n_jobs = os.cpu_count() if jobs is None else max(1, int(jobs))
    skipped = 0
    progress = tqdm(total=n_regions, desc="Writing regions", unit="region")
    if n_jobs == 1:
        _worker_init(ctx)
        for task in _iter_tasks():
            status, path = _build_one_region(task)
            if status == "skipped":
                skipped += 1
            progress.set_postfix_str(os.path.basename(path))
            progress.update(1)
    else:
        from multiprocessing import Pool
        print(f"Building regions with {n_jobs} processes...")
        with Pool(processes=n_jobs, initializer=_worker_init, initargs=(ctx,)) as pool:
            for status, path in pool.imap_unordered(_build_one_region, _iter_tasks()):
                if status == "skipped":
                    skipped += 1
                progress.set_postfix_str(os.path.basename(path))
                progress.update(1)
    progress.close()
    if resume and skipped:
        print(f"Resume: skipped {skipped} already-generated regions")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--tiff", required=True, help="tiff file path")
    parser.add_argument("--output", required=True, help="output folder")
    parser.add_argument("--road", required=False, help="road tiff file path", default=None)
    parser.add_argument("--bldg", required=False, help="building tiff file path", default=None)
    parser.add_argument("--water", required=False, help="water tiff file path", default=None)
    parser.add_argument("--tnm", required=False, help="tnm tiff file path", default=None)
    parser.add_argument("--scale", type=float, default=None,
                        help="垂直スケール係数（省略時は自動計算）")
    parser.add_argument("--biome", type=str, default=None,
                        choices=["default", "canyon", "desert", "red_desert"],
                        help="ブロックパレット: default=草/土/石, canyon=砂岩/テラコッタ地層, "
                             "desert=砂/砂岩, red_desert=赤砂/赤砂岩")
    parser.add_argument("--water-level", type=float, default=None,
                        help="水面の標高（メートル）。この標高以下の地形に水を充填")
    parser.add_argument("--no-resample", action="store_true",
                        help="1ピクセル=1ブロックのまま（リサンプリングしない）")
    parser.add_argument("--meters-per-block", type=float, default=1.0,
                        help="水平縮尺: 1ブロックが表す実メートル数（既定1.0。例:100で100m/block）")
    parser.add_argument("--smooth", type=float, default=0.0,
                        help="地形の平滑化: 標高にかけるガウシアンのsigma（ブロック単位、既定0=無効。例:1.5）")
    parser.add_argument("--antennas", type=str, default=None, action="append",
                        help="アンテナ座標CSV(label,lon,lat)。各位置の地表に光るブロックを配置。"
                             "複数指定可（--antenna-block と指定順で対応）")
    parser.add_argument("--antenna-block", type=str, default=None, action="append",
                        help="アンテナマーカーのブロック名（既定sea_lantern）。--antennas と同数指定")
    parser.add_argument("--antenna-dy", type=int, default=None, action="append",
                        help="マーカーの地表からのYオフセット（既定0=地表ブロックを置換、1=地表の上に設置）。"
                             "--antennas と指定順で対応")
    parser.add_argument("--road-block", type=str, default="gray_concrete_powder",
                        help="道路ブロック名（road値>200。既定gray_concrete_powder。例:packed_mud）")
    parser.add_argument("--pad", required=False, help="舗装/造成面TIFF（滑走路・apron・construction等）", default=None)
    parser.add_argument("--pad-block", type=str, default="smooth_sandstone",
                        help="舗装/造成面のブロック名（pad値>200。既定smooth_sandstone）")
    parser.add_argument("--mesh", required=False, help="グラウンドプレーン(金網)TIFF（アンテナ下の円盤）", default=None)
    parser.add_argument("--mesh-block", type=str, default="light_gray_concrete",
                        help="グラウンドプレーンのブロック名（mesh値>200。既定light_gray_concrete。例:iron_block）")
    parser.add_argument("--extend-height", action="store_true",
                        help="高さ制限を撤廃（カスタムdimension datapackを出力し、最大Y=2031まで生成）")
    parser.add_argument("--max-height", type=int, default=None,
                        help="--extend-height時の天井Y（省略時は最大の2031）")
    parser.add_argument("--datapack-format", type=int, default=12,
                        help="datapackのpack_format（既定12=MC1.19.4）")
    parser.add_argument("--resume", action="store_true",
                        help="既に書き出し済みのregion(.mca)をスキップして続きから生成")
    parser.add_argument("--jobs", type=int, default=None,
                        help="region生成の並列プロセス数（既定=CPUコア数、1で逐次）")
    parser.add_argument("--origin", type=str, default=None,
                        help="地図の左上の画素を置くブロック座標 X,Z（例: --origin=-4201,1562）。"
                             "省略時は従来どおり画像の中心を原点にする")
    parser.add_argument("--anchor", type=str, default=None,
                        help="高さの基準 標高:Y（例: --anchor=-2:62 で標高-2をY=62に置く）。"
                             "省略時は従来どおり最低点をY=-60にする。--scale はこの基準を中心に効く")
    parser.add_argument("--seam-seed", type=str, default=None,
                        help="外周の帯でつなぐシードの地表（scripts/read_bedrock_surface.py の npz）。"
                             "--origin と --anchor が必要")
    parser.add_argument("--seam-band", type=int, default=96,
                        help="外周の帯の幅（ブロック、既定96）。外の縁は16の倍数へ外向きにそろえる")
    parser.add_argument("--seam-inner", type=str, default=None,
                        help="地図の縁から内側この幅（ブロック）も移り変わりに使い、地図の高さをシードの地表へ近づける。"
                             "1つの値か 西,東,北,南 の4つ（既定0。地図と周りの高さの差が大きいとき用。この範囲の地形は実際と変わる）")
    parser.add_argument("--seam-protect", type=str, default=None,
                        help="変えない範囲の tif（--tiff と同じ格子。0 以外の画素は --seam-inner でも高さと水を変えず、"
                             "近づくほど下げる量を 0 へ近づける）")
    parser.add_argument("--seabed-block", type=str, default=None,
                        help="--water-level で水を満たした所の底のブロック（例: sand。省略時は従来どおり草/土）")
    parser.add_argument("--trees", type=float, default=0.0,
                        help="草の地表に木を置く割合（列あたり。例: 0.004。既定0=置かない）。"
                             "水・道・建物・変えない範囲のそばと急な所には置かない")
    parser.add_argument("--tree-seed", type=int, default=1, help="木の位置と形を決める乱数の種（既定1）")
    parser.add_argument("--seam-warp", type=float, default=0.6,
                        help="帯の中のつなぎ方をゆらす強さ（既定0.6、0で縁と平行な直線の水際）")
    parser.add_argument("--seam-noise-seed", type=int, default=1, help="帯のゆらぎの乱数の種（既定1）")
    parser.add_argument("--sea-y", type=int, default=62,
                        help="帯の中で水を満たす水面のY（既定62。統合版の海と川の水面）")
    args = parser.parse_args()

    origin = None
    if args.origin is not None:
        ox, oz = (int(v) for v in args.origin.split(","))
        origin = (ox, oz)
    anchor = None
    if args.anchor is not None:
        av, ay = args.anchor.split(":")
        anchor = (float(av), int(ay))
    seam = None
    if args.seam_seed is not None:
        if origin is None or anchor is None:
            parser.error("--seam-seed には --origin と --anchor が必要です")
        seam = {"seed": args.seam_seed, "band": args.seam_band, "warp": args.seam_warp,
                "noise_seed": args.seam_noise_seed, "sea_y": args.sea_y}
        if args.seam_inner:
            try:
                vals = [int(v) for v in args.seam_inner.split(",")]
            except ValueError:
                vals = []
            if len(vals) not in (1, 4) or min(vals) < 0:
                parser.error("--seam-inner は 0 以上の 1 つの値か、西,東,北,南 の 4 つです")
            if any(vals):  # 0 以外を指定したときだけ manifest に入れる（以前の出力と比べられるように）
                seam["inner"] = vals[0] if len(vals) == 1 else vals
        if args.seam_protect:
            seam["protect"] = args.seam_protect
    elif args.seam_protect:
        parser.error("--seam-protect は --seam-seed と一緒に使います")

    resample = not args.no_resample

    tiff_file = args.tiff
    road_file = args.road
    bldg_file = args.bldg
    water_file = args.water
    tnm_file = args.tnm
    output_folder = args.output
    os.makedirs(output_folder, exist_ok=True)

    # tiffファイルを読み込む
    print(f"Reading tiff file: {tiff_file}")
    mpb = args.meters_per_block
    df = tiff_to_frame(tiff_file, output_folder, resample=resample, meters_per_block=mpb,
                       smooth=args.smooth, origin=origin)
    df_road = None
    df_bldg = None
    df_water = None
    df_tnm = None
    # 道路ファイルを読み込む
    if road_file is not None:
        df_road = tiff_to_frame(road_file, output_folder, resample=resample, meters_per_block=mpb, origin=origin)

    if bldg_file is not None:
        df_bldg = tiff_to_frame(bldg_file, output_folder, resample=resample, meters_per_block=mpb, origin=origin)

    if water_file is not None:
        df_water = tiff_to_frame(water_file, output_folder, resample=resample, meters_per_block=mpb, origin=origin)
    if tnm_file is not None:
        df_tnm = tiff_to_frame(tnm_file, output_folder, resample=resample, meters_per_block=mpb, origin=origin)
    df_pad = None
    if args.pad is not None:
        df_pad = tiff_to_frame(args.pad, output_folder, resample=resample, meters_per_block=mpb, origin=origin)
    df_protect = None
    if args.seam_protect is not None:
        df_protect = tiff_to_frame(args.seam_protect, output_folder, resample=resample, meters_per_block=mpb,
                                   origin=origin)
    df_mesh = None
    if args.mesh is not None:
        df_mesh = tiff_to_frame(args.mesh, output_folder, resample=resample, meters_per_block=mpb, origin=origin)

    # アンテナ座標を地形と同じグリッドでブロック座標へ変換（CSVごとにブロックを対応付け）
    antennas = None
    if args.antennas:
        blocks = args.antenna_block or []
        dys = args.antenna_dy or []
        antennas = []
        for i, csv_path in enumerate(args.antennas):
            adf = antennas_to_blocks(tiff_file, csv_path, resample=resample, meters_per_block=mpb, origin=origin)
            antennas.append((adf, blocks[i] if i < len(blocks) else "sea_lantern",
                             dys[i] if i < len(dys) else 0))

    # マップを作成
    df_to_map(df, df_road, df_bldg, df_water, df_tnm,
              scale=args.scale, biome=args.biome, water_level=args.water_level,
              extend_height=args.extend_height, max_height=args.max_height,
              datapack_format=args.datapack_format, output_folder=output_folder,
              resume=args.resume, jobs=args.jobs,
              antennas=antennas,
              road_block=args.road_block,
              pad_df=df_pad, pad_block=args.pad_block,
              mesh_df=df_mesh, mesh_block=args.mesh_block,
              anchor=anchor, seam=seam, origin=origin, protect_df=df_protect,
              seabed_block=args.seabed_block, trees=args.trees, tree_seed=args.tree_seed)