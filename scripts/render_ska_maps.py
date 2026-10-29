#!/usr/bin/env python3
"""SKA統合ワールド用の「バニラMinecraft地図風」テクスチャ(1008x1008)を2枚描く。

バニラ地図のレンダリング流儀を模倣する:
- Minecraftマップカラーパレット（ブロック→基本色）
- 北隣ピクセルとの標高比較で 255/220/180 の3段階シェーディング
- 504x504 マップピクセル（約10ブロック/px、優先度サンプリング）
  → ニアレスト2倍で 1008x1008 のドット絵調に
- アンテナ/道路/滑走路/土台は優先度サンプリングで潰さず強調
- スポーンはバニラ地図のバナーマーカー風

実行: uv run --with rasterio --with scipy --with numpy --with pandas --with pillow \
        python scripts/render_ska_maps.py
出力: build/map_ska_mid_1008.png / build/map_ska_low_1008.png
"""
import math
import os

import numpy as np
import pandas as pd
import rasterio
from PIL import Image, ImageDraw
from scipy.ndimage import gaussian_filter, zoom

ROOT = os.path.join(os.path.dirname(__file__), "..")
N = 5000        # 元TIFF一辺[px]=[block]
P = 504         # マップピクセル数（1px ≈ 9.92 block）
UP = 2          # ニアレスト拡大 → 1008
CENTER = {"mid": (-30.713, 21.444), "low": (-26.82472208, 116.7644482)}

# Minecraftマップ基本色（Java MapColor準拠）
ORANGE = (216, 127, 51)        # red_sand / red_sandstone
TERRA_ORANGE = (159, 82, 36)   # orange_terracotta（急斜面の露出）
SAND = (247, 233, 163)         # sand / sandstone
GRAY = (76, 76, 76)            # gray_concrete_powder（mid道路・ディッシュ土台）
DIRT = (151, 109, 77)          # packed_mud（low未舗装道）
METAL = (167, 167, 167)        # iron_block（lowグラウンドプレーン）
QUARTZ = (255, 252, 245)       # sea_lantern（アンテナマーカー）/ low滑走路・建物の強調
YELLOW = (229, 229, 51)        # glowstone（HERA）

# バニラの明度3段階 + 急斜面用の一段暗
SH = (180, 220, 255)


def to_px(name, lat, lon):
    clat, clon = CENTER[name]
    half = N / 2.0
    dlat = half / 110540.0
    dlon = half / (111320.0 * math.cos(math.radians(clat)))
    W, E, Sn, Nn = clon - dlon, clon + dlon, clat - dlat, clat + dlat
    return (lon - W) / (E - W) * N, (Nn - lat) / (Nn - Sn) * N


def cell_mask(path, cover=0.08, thr=100):
    """元TIFF→マップピクセル格子の被覆率マスク（BOX=面積平均で細線も拾う）。"""
    with rasterio.open(path) as r:
        a = ((r.read(1) > thr) * 255).astype("u1")
    cov = np.asarray(Image.fromarray(a).resize((P, P), Image.BOX), "f4") / 255
    return cov > cover


def antenna_cells(csv, name, group_station=False):
    p = pd.read_csv(csv)
    if group_station:
        p["st"] = p["label"].str.rsplit("_", n=1).str[0]
        p = p.groupby("st")[["lon", "lat"]].mean().reset_index()
    cells = set()
    for lon, lat in zip(p.lon, p.lat):
        x, y = to_px(name, lat, lon)
        if 0 <= x < N and 0 <= y < N:
            cells.add((int(y * P / N), int(x * P / N)))
    return cells


def vanilla_shade(elev, flat_level=1):
    """北隣との標高差で 0/1/2 (=180/220/255) を返す。バニラ地図と同じ流儀。"""
    lv = np.full(elev.shape, flat_level, "i1")
    d = np.zeros_like(elev)
    d[1:] = elev[1:] - elev[:-1]          # 行0=北。北より高い→明、低い→暗
    lv[d > 0.35] = 2
    lv[d < -0.35] = 0
    return lv


def compose(name, base_colors, shade_lv, out_png, markers=(), spawn=None):
    """色インデックス配列+シェードで最終画像を組む。"""
    img = np.zeros((P, P, 3), "u1")
    for i in range(3):
        img[..., i] = (base_colors[..., i].astype("f4") * np.take(SH, shade_lv) / 255).astype("u1")
    im = Image.fromarray(img).resize((P * UP, P * UP), Image.NEAREST)
    dr = ImageDraw.Draw(im)
    if spawn is not None:
        # バニラ地図のバナーマーカー風（赤）: 旗+ポール、先端=現地
        x, y = spawn
        x, y = x * UP, y * UP
        dr.rectangle([x, y - 14, x + 1, y], fill=(60, 60, 60))          # ポール
        dr.rectangle([x + 2, y - 14, x + 9, y - 6], fill=(176, 46, 38))  # 旗
        dr.rectangle([x + 2, y - 6, x + 5, y - 4], fill=(176, 46, 38))
    # ゲーム用: 全ピクセルα=1（参考bg.pngと同じ仕様） / 確認用: α=255
    rgba = np.dstack([np.asarray(im), np.full((P * UP, P * UP), 1, "u1")])
    Image.fromarray(rgba).save(out_png)
    im.save(out_png.replace(".png", "_preview.png"))
    print(f"wrote {os.path.basename(out_png)} (alpha=1) + _preview.png (alpha=255)")


def render_mid():
    d = f"{ROOT}/build/ska_mid_core_5km"
    with rasterio.open(f"{d}/dem_1m.tif") as r:
        dem = gaussian_filter(r.read(1).astype("f4"), 10)   # ワールドと同じ --smooth 10
    elev = zoom(dem, P / N, order=1)
    slope = np.hypot(*np.gradient(elev))

    colors = np.zeros((P, P, 3), "u1")
    colors[:] = ORANGE
    rng = np.random.default_rng(7)
    # 急斜面はテラコッタ露出、平地に少量の砂岩ノイズ（バニラ地図の質感）
    colors[slope > 0.55] = TERRA_ORANGE
    speck = rng.random((P, P)) < 0.06
    colors[speck & (slope <= 0.55)] = TERRA_ORANGE

    colors[cell_mask(f"{d}/mesh_1m.tif")] = GRAY     # ディッシュ土台
    colors[cell_mask(f"{d}/pad_1m.tif")] = SAND      # 飛行場
    colors[cell_mask(f"{d}/road_1m.tif", cover=0.015)] = GRAY  # 道路(幅5)

    lv = vanilla_shade(elev)
    # アンテナ: sea_lantern(白)+HERA(黄)。1セル+最大明度で目立たせる
    for (r_, c_) in antenna_cells(f"{ROOT}/data/ska/hera_antennas.csv", "mid"):
        colors[r_, c_] = YELLOW; lv[r_, c_] = 2
    for (r_, c_) in antenna_cells(f"{ROOT}/data/ska/ska_mid_antennas.csv", "mid"):
        colors[r_, c_] = QUARTZ; lv[r_, c_] = 2

    compose("mid", colors, lv, f"{ROOT}/build/map_ska_mid_1008.png")


def render_low():
    d = f"{ROOT}/build/ska_low_core_5km"
    colors = np.zeros((P, P, 3), "u1")
    colors[:] = SAND
    rng = np.random.default_rng(7)
    # 平坦な砂漠: わずかな色ゆらぎ（バニラのフラット地図は一様220だが少しだけ質感を）
    speck = rng.random((P, P)) < 0.05
    colors[speck] = (236, 219, 141)

    colors[cell_mask(f"{d}/mesh_1m.tif")] = METAL             # 金網円盤
    colors[cell_mask(f"{d}/pad_1m.tif", cover=0.03)] = QUARTZ  # 滑走路・造成・建物
    colors[cell_mask(f"{d}/road_1m.tif", cover=0.01)] = DIRT   # 未舗装道(幅3)

    lv = np.ones((P, P), "i1")   # フラット
    for (r_, c_) in antenna_cells(
            f"{ROOT}/data/ska/ska_low_dipoles_latlon.csv", "low", group_station=True):
        colors[r_, c_] = QUARTZ; lv[r_, c_] = 2

    # スポーン=メイン建物（ブロック(-550,1243)）
    sx, sy = (-550 + 2500) * P / N, (1243 + 2500) * P / N
    compose("low", colors, lv, f"{ROOT}/build/map_ska_low_1008.png", spawn=(sx, sy))


if __name__ == "__main__":
    render_mid()
    render_low()
