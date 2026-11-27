#!/usr/bin/env python3
"""离线提取产品图白底板，依赖 Python 3.10+、Pillow 和 numpy。

用法：python3 -B scripts/extract_white_bg.py INPUT --out OUTPUT_DIR
OUTPUT_DIR 必须是安装包之外的新目录；每次运行使用新目录以保留旧版本。
模式：auto / alpha / white / black / vision；默认 auto。
Vision 依赖相邻 macos_cutout.swift、macOS 14+ 和 Xcode Command Line Tools。
Swift 模块缓存和中间图像仅存放于本次输出目录的临时子目录，结束后清理。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp"}

FG_ALPHA = 20            # 前景判定阈值（连通域标注用）
STAT_ALPHA = 40          # 统计亮度/饱和度时只取更实心的像素
BBOX_ALPHA = 16          # 计算前景紧致包围盒的阈值

WHITE_SEED_MIN = 235     # 白底洪水填充的种子/连通条件：min(R,G,B) >= 235
WHITE_CHROMA_MAX = 14    # 近白像素的最大色度差（max-min），避免沿浅灰银面蔓延

AUTO_ALPHA_FRACTION = 0.05   # auto: alpha<10 的像素占比 > 5% 视为自带透明通道
AUTO_BORDER_FRACTION = 0.80  # auto: 四边近白像素占比 > 80% 视为白底图

MIN_COMPONENT_AREA = 6       # 小于该面积的连通域不参与注解判定（噪点）
ANNOTATION_AREA_GUARD = 0.40  # 移除面积超过总前景 40% 时整体放弃

EDGE_SOFT_THRESHOLD = 200    # white 模式 1px 边缘柔化：只有比这更亮的像素才降 alpha
EDGE_SOFT_GAIN = 4.0         # alpha 衰减斜率


class ExtractionError(RuntimeError):
    """单张图处理失败；目录批处理时记录后继续处理下一张。"""


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def parse_size(text: str) -> tuple[int, int]:
    normalized = text.strip().lower().replace("×", "x").replace("*", "x")
    parts = normalized.split("x")
    if len(parts) != 2:
        raise ValueError(f"--size 需为 WxH（例如 1200x1600），收到 {text!r}")
    try:
        width, height = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise ValueError(f"--size 需为 WxH（例如 1200x1600），收到 {text!r}") from exc
    if not (64 <= width <= 8000 and 64 <= height <= 8000):
        raise ValueError("--size 每个维度需在 64..8000 之间")
    return width, height


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="extract_white_bg.py",
        description="把产品图统一成干净白底板（透明底 + 白底两种产物）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "输出结构：\n"
            "  <out>/transparent/<stem>_透明底.png\n"
            "  <out>/white/<stem>_白底.png\n"
            "  <out>/contrast_sheet.png   （加 --contact-sheet 时）"
        ),
    )
    parser.add_argument("input", help="输入图片路径，或包含图片的目录")
    parser.add_argument(
        "--out",
        required=True,
        help="安装包之外的新输出目录（必填；已有目录会拒绝）",
    )
    parser.add_argument(
        "--ratio",
        choices=("3:4", "1:1"),
        default="3:4",
        help="画布比例；未给 --size 时决定默认尺寸（默认: 3:4）",
    )
    parser.add_argument("--size", help="画布尺寸 WxH，覆盖 --ratio 的默认尺寸")
    parser.add_argument(
        "--padding",
        type=float,
        default=0.12,
        help="四周留白占画布边长的比例（默认: 0.12）",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "alpha", "white", "black", "vision"),
        default="auto",
        help="抠图模式：auto/alpha/white/black（黑绒布实拍）/vision（默认: auto）",
    )
    parser.add_argument(
        "--no-remove-annotations",
        action="store_true",
        help="保留尺寸标尺线与量体文字（默认会移除）",
    )
    parser.add_argument(
        "--include-duplicates",
        action="store_true",
        help="目录模式下不跳过同 stem 的 jpg/jpeg 副本",
    )
    parser.add_argument(
        "--contact-sheet",
        action="store_true",
        help="额外输出 <out>/contrast_sheet.png 对比图",
    )
    return parser


def resolve_canvas(args: argparse.Namespace) -> tuple[int, int]:
    if args.size:
        return parse_size(args.size)
    return (1600, 1600) if args.ratio == "1:1" else (1200, 1600)


def validate_padding(padding: float) -> float:
    if not (0.0 <= padding < 0.45):
        raise ValueError("--padding 需在 0.0..0.45 之间")
    return padding


# ---------------------------------------------------------------------------
# 输入发现 / 去重
# ---------------------------------------------------------------------------

def discover_inputs(source: Path, include_duplicates: bool) -> list[Path]:
    """返回待处理图片列表；目录模式下默认按 stem 去掉 png 与 jpg 的重复副本。"""
    if source.is_file():
        return [source]
    if not source.is_dir():
        raise ExtractionError(f"输入路径既不是文件也不是目录: {source}")

    files = sorted(
        (
            path
            for path in source.iterdir()
            if path.is_file()
            and path.suffix.lower() in IMAGE_SUFFIXES
            and not path.name.startswith(".")
        ),
        key=lambda path: path.name,
    )
    if not files:
        raise ExtractionError(f"目录内没有可用图片: {source}")
    if include_duplicates:
        return files

    by_stem: dict[str, list[Path]] = {}
    for path in files:
        by_stem.setdefault(path.stem, []).append(path)

    kept: list[Path] = []
    skipped: list[Path] = []
    for group in by_stem.values():
        pngs = [path for path in group if path.suffix.lower() == ".png"]
        jpegs = [path for path in group if path.suffix.lower() in (".jpg", ".jpeg")]
        if pngs and jpegs:
            # 同一图像同时存在 png 与 jpg：png 无损，保留 png，跳过 jpg 副本
            kept.extend(path for path in group if path not in jpegs)
            skipped.extend(jpegs)
        else:
            kept.extend(group)

    if skipped:
        names = "、".join(path.name for path in skipped)
        print(f"跳过重复副本（已有同名 png）: {names}")
    return sorted(kept, key=lambda path: path.name)


# ---------------------------------------------------------------------------
# 连通域：行游程 + 并查集（纯 numpy/Python，8 邻接）
# ---------------------------------------------------------------------------

def _mask_runs(mask: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """返回每一行连续 True 段的 (row, start, end_exclusive)，按行主序排列。"""
    height, width = mask.shape
    padded = np.zeros((height, width + 2), dtype=np.int8)
    padded[:, 1:-1] = mask
    diff = np.diff(padded, axis=1)
    rows_start, starts = np.nonzero(diff == 1)
    _rows_end, ends = np.nonzero(diff == -1)
    return (
        rows_start.astype(np.int64),
        starts.astype(np.int64),
        ends.astype(np.int64),
    )


def label_components(mask: np.ndarray) -> tuple[np.ndarray, int]:
    """8 邻接连通域标注。

    以“行游程”为节点做并查集，避免逐像素 BFS；1264x848 图上通常 < 100 ms。
    返回 (labels, count)，labels 为 int32，背景/非 mask 像素为 0，组件编号 1..count。
    """
    height, width = mask.shape
    labels = np.zeros((height, width), dtype=np.int32)
    if not mask.any():
        return labels, 0

    rows, starts, ends = _mask_runs(mask)
    run_count = rows.size
    if run_count == 0:
        return labels, 0

    parent = np.arange(run_count, dtype=np.int64)

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = int(parent[index])
        return index

    row_offsets = np.searchsorted(rows, np.arange(height + 1))
    for y in range(height - 1):
        i = int(row_offsets[y])
        i_end = int(row_offsets[y + 1])
        j = int(row_offsets[y + 1])
        j_end = int(row_offsets[y + 2])
        while i < i_end and j < j_end:
            # 8 邻接：区间相交或对角相邻（半开区间下 sc[j] == ec[i] 也算相连）
            if starts[i] <= ends[j] and starts[j] <= ends[i]:
                root_a = find(i)
                root_b = find(j)
                if root_a != root_b:
                    if root_a < root_b:
                        parent[root_b] = root_a
                    else:
                        parent[root_a] = root_b
                if ends[i] < ends[j]:
                    i += 1
                else:
                    j += 1
            elif ends[i] <= starts[j]:
                i += 1
            else:
                j += 1

    roots = np.fromiter((find(index) for index in range(run_count)), dtype=np.int64, count=run_count)
    _unique, inverse = np.unique(roots, return_inverse=True)
    run_label = (inverse + 1).astype(np.int32)

    lengths = ends - starts
    total = int(lengths.sum())
    offsets = np.zeros(run_count, dtype=np.int64)
    if run_count > 1:
        np.cumsum(lengths[:-1], out=offsets[1:])
    local = np.arange(total, dtype=np.int64) - np.repeat(offsets, lengths)
    flat_index = np.repeat(rows * width + starts, lengths) + local
    labels.reshape(-1)[flat_index] = np.repeat(run_label, lengths)
    return labels, int(_unique.size)


def _run_length_map(mask: np.ndarray, *, by_row: bool) -> np.ndarray:
    """每个 True 像素所在连续段的长度（按行或按列统计）。"""
    work = mask if by_row else mask.T
    lengths = np.zeros(work.shape, dtype=np.int32)
    for index in range(work.shape[0]):
        line = work[index]
        if not line.any():
            continue
        edges = np.flatnonzero(
            np.diff(np.concatenate(([0], line.astype(np.int8), [0])))
        )
        for start, end in zip(edges[0::2], edges[1::2]):
            lengths[index, start:end] = end - start
    return lengths if by_row else lengths.T


def _is_axis_aligned_thin_stroke(
    component: np.ndarray,
    *,
    max_thickness: int = 4,
    min_long_side: int = 16,
    min_ratio: float = 2.5,
) -> bool:
    """判断局部蒙版是否是轴对齐细长笔画（尺寸标尺线的典型形态）。"""
    height, width = component.shape
    if max(height, width) < min_long_side:
        return False
    if width >= height * min_ratio:
        column_runs = _run_length_map(component, by_row=False)
        return float((column_runs[component] <= max_thickness).mean()) > 0.85
    if height >= width * min_ratio:
        row_runs = _run_length_map(component, by_row=True)
        return float((row_runs[component] <= max_thickness).mean()) > 0.85
    return False


# ---------------------------------------------------------------------------
# 注解（标尺线 / 量体文字）移除
# ---------------------------------------------------------------------------

def strip_annotations(rgba: np.ndarray, *, quiet: bool = False) -> int:
    """就地清除疑似尺寸标尺线/量体文字，返回移除的组件数。"""
    alpha = rgba[..., 3]
    foreground = alpha >= FG_ALPHA
    total_foreground = int(foreground.sum())
    if total_foreground < 64:
        return 0

    labels, component_count = label_components(foreground)
    if component_count == 0:
        return 0

    counts = np.bincount(labels.reshape(-1), minlength=component_count + 1)

    # 几何信息取自 alpha >= 20 的前景像素
    ys, xs = np.nonzero(foreground)
    component_of_pixel = labels[ys, xs]
    big = np.iinfo(np.int64).max
    x0 = np.full(component_count + 1, big, dtype=np.int64)
    y0 = np.full(component_count + 1, big, dtype=np.int64)
    x1 = np.full(component_count + 1, -1, dtype=np.int64)
    y1 = np.full(component_count + 1, -1, dtype=np.int64)
    np.minimum.at(x0, component_of_pixel, xs)
    np.minimum.at(y0, component_of_pixel, ys)
    np.maximum.at(x1, component_of_pixel, xs)
    np.maximum.at(y1, component_of_pixel, ys)

    # 外观信息取自 alpha >= 40 的像素（避免边缘混合色污染中位数）
    rgb = rgba[..., :3].astype(np.float32)
    luma = rgb[..., 0] * 0.299 + rgb[..., 1] * 0.587 + rgb[..., 2] * 0.114
    saturation = rgb.max(axis=2) - rgb.min(axis=2)

    solid = alpha >= STAT_ALPHA
    solid_y, solid_x = np.nonzero(solid)
    if solid_y.size == 0:
        return 0
    solid_component = labels[solid_y, solid_x]
    ordered = np.argsort(solid_component, kind="stable")
    solid_component_sorted = solid_component[ordered]
    luma_sorted = luma[solid_y, solid_x][ordered]
    saturation_sorted = saturation[solid_y, solid_x][ordered]

    height, width = foreground.shape
    bar_thickness = 64.0
    removed: list[int] = []

    for component_id in range(1, component_count + 1):
        area = int(counts[component_id])
        if area < MIN_COMPONENT_AREA:
            continue
        bx0 = int(x0[component_id])
        by0 = int(y0[component_id])
        bx1 = int(x1[component_id])
        by1 = int(y1[component_id])
        box_width = bx1 - bx0 + 1
        box_height = by1 - by0 + 1
        if box_width <= 0 or box_height <= 0:
            continue

        left = int(np.searchsorted(solid_component_sorted, component_id, side="left"))
        right = int(np.searchsorted(solid_component_sorted, component_id, side="right"))
        if right <= left:
            continue
        median_luma = float(np.median(luma_sorted[left:right]))
        if median_luma >= 130.0:
            continue
        p90_saturation = float(np.percentile(saturation_sorted[left:right], 90))
        if p90_saturation >= 35.0:
            continue

        fill_ratio = area / float(box_width * box_height)

        if median_luma < 120.0:
            # (a1) 竖向标尺：细、高、填充率低
            vertical_bar = (
                box_width <= max(bar_thickness, 0.06 * width)
                and box_height >= 0.08 * height
                and fill_ratio < 0.35
            )
            # (a2) 横向标尺：细、宽、填充率低
            horizontal_bar = (
                box_height <= max(bar_thickness, 0.06 * height)
                and box_width >= 0.08 * width
                and fill_ratio < 0.35
            )
            if vertical_bar or horizontal_bar:
                removed.append(component_id)
                continue
            # (a3) 轴对齐细笔画（>85% 像素属于 <=4px 的横/竖行程）
            local_mask = labels[by0:by1 + 1, bx0:bx1 + 1] == component_id
            if _is_axis_aligned_thin_stroke(local_mask):
                removed.append(component_id)
                continue

        # (b) 量体文字字形：深色中性、体积小
        if (
            box_width < 0.06 * width
            and box_height < 0.08 * height
            and area < 0.01 * total_foreground
        ):
            removed.append(component_id)

    if not removed:
        return 0

    removed_area = int(counts[np.asarray(removed, dtype=np.int64)].sum())
    if removed_area > ANNOTATION_AREA_GUARD * total_foreground:
        if not quiet:
            print(
                f"    警告: 疑似注解区域占前景 {removed_area / total_foreground:.0%} > 40%，"
                "已整体放弃移除（避免误删产品）"
            )
        return 0

    rgba[np.isin(labels, np.asarray(removed, dtype=np.int32))] = 0
    return len(removed)


# ---------------------------------------------------------------------------
# 白底提取
# ---------------------------------------------------------------------------

def _background_from_border(whiteish: np.ndarray) -> np.ndarray:
    """返回与图像四边连通的近白区域（True = 背景）。"""
    labels, component_count = label_components(whiteish)
    if component_count == 0:
        return np.zeros(whiteish.shape, dtype=bool)
    border_ids = np.unique(
        np.concatenate((labels[0], labels[-1], labels[:, 0], labels[:, -1]))
    )
    border_ids = border_ids[border_ids > 0]
    if border_ids.size == 0:
        return np.zeros(whiteish.shape, dtype=bool)
    return np.isin(labels, border_ids)


def _soften_anti_aliased_edge(rgb: np.ndarray, alpha: np.ndarray, background: np.ndarray) -> np.ndarray:
    """只把“紧贴背景、且本身足够白”的 1px 边缘像素降为半透明。

    亮银面、珍珠本体只要不紧贴背景，alpha 一律保持 255，不会被掏空。
    """
    neighbour_background = np.zeros_like(background)
    neighbour_background[1:, :] |= background[:-1, :]
    neighbour_background[:-1, :] |= background[1:, :]
    neighbour_background[:, 1:] |= background[:, :-1]
    neighbour_background[:, :-1] |= background[:, 1:]

    edge = (alpha > 0) & neighbour_background
    if not edge.any():
        return alpha

    darkest = rgb.min(axis=2).astype(np.float32)
    softened = np.clip((255.0 - darkest) * EDGE_SOFT_GAIN, 0.0, 255.0)
    only_white = darkest > EDGE_SOFT_THRESHOLD
    target = edge & only_white
    alpha[target] = np.minimum(alpha[target], softened[target].astype(np.uint8))
    return alpha


def _unpremultiply_from_white(rgb: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """已知 C = a*F + (1-a)*255，反解 F，去掉半透明边缘的白边。"""
    ratio = (alpha.astype(np.float32) / 255.0)[..., None]
    safe = np.maximum(ratio, 1.0 / 512.0)
    recovered = (rgb.astype(np.float32) - 255.0 * (1.0 - ratio)) / safe
    recovered = np.where(ratio > 0.002, recovered, 0.0)
    return np.clip(recovered, 0.0, 255.0).astype(np.uint8)


def extract_white_rgba(image: Image.Image) -> np.ndarray:
    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    channel_min = rgb.min(axis=2)
    channel_max = rgb.max(axis=2)
    whiteish = (channel_min >= WHITE_SEED_MIN) & (
        (channel_max.astype(np.int16) - channel_min.astype(np.int16)) <= WHITE_CHROMA_MAX
    )

    background = _background_from_border(whiteish)
    coverage = float(background.mean())
    if coverage < 0.02:
        print(
            f"    警告: 与四边连通的近白区域仅 {coverage:.1%}，白底可能不完整；"
            "可改用 --mode vision"
        )

    alpha = np.where(background, 0, 255).astype(np.uint8)
    alpha = _soften_anti_aliased_edge(rgb, alpha, background)
    foreground_rgb = _unpremultiply_from_white(rgb, alpha)
    foreground_rgb[alpha == 0] = 0
    return np.dstack((foreground_rgb, alpha))


# ---------------------------------------------------------------------------
# alpha / Vision 模式
# ---------------------------------------------------------------------------

def extract_alpha_rgba(image: Image.Image) -> np.ndarray:
    rgba = np.array(image.convert("RGBA"), dtype=np.uint8)
    alpha = rgba[..., 3]
    alpha[alpha < 8] = 0
    return rgba


def extract_vision_rgba(path: Path, out_root: Path) -> np.ndarray:
    swift_script = Path(__file__).resolve().parent / "macos_cutout.swift"
    if not swift_script.is_file():
        raise ExtractionError(f"缺少 Vision 抠图脚本: {swift_script}")
    if shutil.which("swift") is None:
        raise ExtractionError("找不到 swift 命令；Vision 模式需要安装 Xcode Command Line Tools")

    with tempfile.TemporaryDirectory(prefix=".vision-", dir=out_root) as temp_dir:
        output = Path(temp_dir) / "foreground.png"
        command = [
            "swift", "-module-cache-path", str(Path(temp_dir) / "module-cache"),
            str(swift_script), str(path.resolve()), "--out", temp_dir,
        ]
        environment = os.environ.copy()
        environment["CLANG_MODULE_CACHE_PATH"] = str(Path(temp_dir) / "clang-cache")
        environment["SWIFT_MODULECACHE_PATH"] = str(Path(temp_dir) / "module-cache")
        try:
            completed = subprocess.run(
                command,
                cwd=temp_dir,
                env=environment,
                capture_output=True,
                text=True,
                timeout=300,
            )
        except subprocess.TimeoutExpired as exc:
            raise ExtractionError("macos_cutout.swift 超时（300s）") from exc
        except OSError as exc:
            raise ExtractionError(f"无法执行 swift: {exc}") from exc

        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise ExtractionError(f"macos_cutout.swift 失败: {detail or '未知错误'}")
        if not output.is_file():
            raise ExtractionError("macos_cutout.swift 未生成输出文件")

        with Image.open(output) as image:
            return np.array(image.convert("RGBA"), dtype=np.uint8)


# ---------------------------------------------------------------------------
# 模式判定
# ---------------------------------------------------------------------------

def extract_black_rgba(image: Image.Image) -> np.ndarray:
    """黑绒布实拍专用去底：去掉外部黑绒布 + 项链/蝴蝶结等封闭镂空内的纯黑绒布。"""
    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    channel_max = rgb.max(axis=2)
    channel_min = rgb.min(axis=2)
    chroma = channel_max.astype(np.int16) - channel_min.astype(np.int16)

    # 外部黑绒布（含轻微灰尘/绒面反光）：从四边连通剔除
    dark_velvet = (channel_max <= 44) & (chroma <= 22)
    background = _background_from_border(dark_velvet)

    # 封闭镂空内（如项链圈、蝴蝶结孔）的纯黑绒布：要求极黑且低饱和，避免掏空深色宝石/贝壳
    interior_black = (~background) & (channel_max <= 22) & (chroma <= 10)
    if interior_black.any():
        labels, count = label_components(interior_black)
        if count > 0:
            counts = np.bincount(labels.reshape(-1), minlength=count + 1)
            # 忽略极小暗点（如金属暗缝），保留足够明显的纯黑绒布镂空孔
            hole_ids = np.nonzero(counts[1:] >= 40)[0] + 1
            if hole_ids.size > 0:
                background |= np.isin(labels, hole_ids)

    # 清理背景中孤立的极小灰尘噪点（面积 < 0.03% 画幅且远离主体）
    fg_raw = ~background
    if fg_raw.any():
        fg_labels, fg_count = label_components(fg_raw)
        if fg_count > 1:
            fg_counts = np.bincount(fg_labels.reshape(-1), minlength=fg_count + 1)
            max_area = int(fg_counts[1:].max())
            min_keep = max(80, int(max_area * 0.015))
            dust_ids = np.nonzero(fg_counts[1:] < min_keep)[0] + 1
            if dust_ids.size > 0:
                background |= np.isin(fg_labels, dust_ids)

    alpha = np.where(background, 0, 255).astype(np.uint8)

    # 紧贴黑底的 1-2px 半透明过渡边缘柔化并反预乘去黑边
    nb = np.zeros_like(background)
    nb[1:, :] |= background[:-1, :]
    nb[:-1, :] |= background[1:, :]
    nb[:, 1:] |= background[:, :-1]
    nb[:, :-1] |= background[:, 1:]
    edge = (alpha > 0) & nb
    if edge.any():
        brightest = channel_max.astype(np.float32)
        softened = np.clip((brightest - 20.0) * (255.0 / 60.0), 0.0, 255.0)
        only_dark_edge = brightest < 80.0
        target = edge & only_dark_edge
        alpha[target] = np.minimum(alpha[target], softened[target].astype(np.uint8))

    ratio = (alpha.astype(np.float32) / 255.0)[..., None]
    safe = np.maximum(ratio, 1.0 / 512.0)
    recovered = np.where(ratio > 0.02, rgb.astype(np.float32) / safe, 0.0)
    fg_rgb = np.clip(recovered, 0.0, 255.0).astype(np.uint8)
    fg_rgb[alpha == 0] = 0
    return np.dstack((fg_rgb, alpha))


def decide_mode(image: Image.Image) -> str:
    has_alpha = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
    if has_alpha:
        alpha = np.asarray(image.convert("RGBA"))[..., 3]
        if float((alpha < 10).mean()) > AUTO_ALPHA_FRACTION:
            return "alpha"

    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    border = np.concatenate(
        (rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]), axis=0
    )
    near_white = float(((border >= 240).all(axis=1)).mean())
    if near_white > AUTO_BORDER_FRACTION:
        return "white"
    return "vision"


# ---------------------------------------------------------------------------
# 输出标准化
# ---------------------------------------------------------------------------

def _resize_rgba_premultiplied(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """预乘 alpha 后再缩放，避免完全透明像素的 RGB 拖出黑边。"""
    if image.size == size:
        return image
    data = np.asarray(image, dtype=np.float32)
    ratio = data[..., 3:4] / 255.0
    premultiplied = data.copy()
    premultiplied[..., :3] *= ratio
    premultiplied_image = Image.fromarray(
        np.clip(premultiplied, 0.0, 255.0).astype(np.uint8)
    )
    channels = [
        channel.resize(size, Image.Resampling.LANCZOS)
        for channel in premultiplied_image.split()
    ]
    resized = Image.merge("RGBA", channels)
    result = np.asarray(resized, dtype=np.float32)
    alpha = result[..., 3:4] / 255.0
    safe = np.maximum(alpha, 1.0 / 512.0)
    result[..., :3] = np.where(alpha > 0.002, result[..., :3] / safe, 0.0)
    return Image.fromarray(np.clip(result, 0.0, 255.0).astype(np.uint8))


def standardize(
    rgba: np.ndarray,
    canvas_size: tuple[int, int],
    padding: float,
) -> tuple[Image.Image, Image.Image]:
    """裁剪到前景紧致包围盒，等比放入画布居中，返回（透明底, 白底）。"""
    alpha = rgba[..., 3]
    ys, xs = np.nonzero(alpha >= BBOX_ALPHA)
    if ys.size == 0:
        raise ExtractionError("前景为空：抠图后没有任何不透明像素")

    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    cropped = Image.fromarray(np.ascontiguousarray(rgba[y0:y1, x0:x1]))

    canvas_width, canvas_height = canvas_size
    available_width = canvas_width * (1.0 - 2.0 * padding)
    available_height = canvas_height * (1.0 - 2.0 * padding)
    scale = min(available_width / (x1 - x0), available_height / (y1 - y0))
    target_size = (
        max(1, int(round((x1 - x0) * scale))),
        max(1, int(round((y1 - y0) * scale))),
    )

    resized = _resize_rgba_premultiplied(cropped, target_size)
    canvas = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
    canvas.alpha_composite(
        resized,
        ((canvas_width - target_size[0]) // 2, (canvas_height - target_size[1]) // 2),
    )

    white_canvas = Image.new("RGBA", canvas_size, (255, 255, 255, 255))
    white_plate = Image.alpha_composite(white_canvas, canvas).convert("RGB")
    return canvas, white_plate


# ---------------------------------------------------------------------------
# 单图流水线
# ---------------------------------------------------------------------------

def extract_rgba(image: Image.Image, path: Path, mode: str, out_root: Path) -> tuple[np.ndarray, str]:
    if mode == "alpha":
        rgba = extract_alpha_rgba(image)
        if float((rgba[..., 3] >= 250).mean()) > 0.995:
            print(f"    提示: {path.name} 的 alpha 几乎全不透明，回退 white 模式")
            return extract_white_rgba(image), "white"
        return rgba, "alpha"
    if mode == "white":
        return extract_white_rgba(image), "white"
    if mode == "black":
        return extract_black_rgba(image), "black"
    if mode == "vision":
        return extract_vision_rgba(path, out_root), "vision"
    raise ExtractionError(f"未知模式: {mode}")


def unique_stem(stem: str, registry: dict[str, int]) -> str:
    base = stem or "image"
    candidate = base
    index = 1
    while candidate.casefold() in registry:
        index += 1
        candidate = f"{base}_{index}"
    registry[candidate.casefold()] = 1
    return candidate


# ---------------------------------------------------------------------------
# 对比图
# ---------------------------------------------------------------------------

def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    )
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except (OSError, ValueError):
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def _fit_thumbnail(
    image: Image.Image,
    box: tuple[int, int, int, int],
    background: tuple[int, int, int],
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """把图片按比例放进 (x, y, w, h) 盒子，返回 (整块背景图, 图片实际矩形)。"""
    x, y, box_width, box_height = box
    rgba = image.convert("RGBA")
    fitted = ImageOps.contain(rgba, (box_width, box_height), Image.Resampling.LANCZOS)
    tile = Image.new("RGB", (box_width, box_height), background)
    offset = ((box_width - fitted.width) // 2, (box_height - fitted.height) // 2)
    tile.paste(fitted, offset, fitted)
    rect = (x + offset[0], y + offset[1], fitted.width, fitted.height)
    return tile, rect


def build_contact_sheet(entries: Sequence[dict], output_path: Path) -> None:
    cell_width, cell_height = 380, 500
    page_pad, column_gap, label_height, row_gap = 24, 28, 30, 18
    width = page_pad * 2 + cell_width * 2 + column_gap
    height = page_pad * 2 + len(entries) * (label_height + cell_height + row_gap)
    sheet = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    font = _load_font(16)

    for index, entry in enumerate(entries):
        top = page_pad + index * (label_height + cell_height + row_gap)
        label = entry["name"]
        while draw.textlength(label, font=font) > width - page_pad * 2 - 8 and len(label) > 8:
            label = label[:-2]
        if label != entry["name"]:
            label += "…"
        draw.text((page_pad, top + 4), label, font=font, fill=(38, 38, 38))

        body_top = top + label_height
        original_tile, _ = _fit_thumbnail(
            entry["original"], (page_pad, body_top, cell_width, cell_height), (240, 240, 240)
        )
        sheet.paste(original_tile, (page_pad, body_top))

        right_x = page_pad + cell_width + column_gap
        white_tile, rect = _fit_thumbnail(
            entry["white"], (right_x, body_top, cell_width, cell_height), (255, 255, 255)
        )
        sheet.paste(white_tile, (right_x, body_top))
        rect_x, rect_y, rect_w, rect_h = rect
        draw.rectangle(
            (rect_x, rect_y, rect_x + rect_w - 1, rect_y + rect_h - 1),
            outline=(221, 221, 221),
            width=1,
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(output_path, optimize=True)
    print(f"对比图: {output_path}")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def process_image(
    path: Path,
    canvas_size: tuple[int, int],
    padding: float,
    mode: str,
    remove_annotations: bool,
    out_root: Path,
) -> tuple[Image.Image, Image.Image, str, int]:
    try:
        with Image.open(path) as opened:
            image = ImageOps.exif_transpose(opened)
            image.load()
    except OSError as exc:
        raise ExtractionError(f"无法读取图片: {exc}") from exc

    resolved_mode = decide_mode(image) if mode == "auto" else mode
    rgba, used_mode = extract_rgba(image, path, resolved_mode, out_root)
    rgba = np.array(rgba, dtype=np.uint8, copy=True)

    removed = 0
    if remove_annotations:
        removed = strip_annotations(rgba)

    transparent, white = standardize(rgba, canvas_size, padding)
    return transparent, white, used_mode, removed


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        canvas_size = resolve_canvas(args)
        padding = validate_padding(args.padding)
    except ValueError as exc:
        parser.error(str(exc))

    source = Path(args.input).expanduser().resolve()
    out_root = Path(args.out).expanduser().resolve()
    package_root = Path(__file__).resolve().parent.parent
    if out_root == package_root or package_root in out_root.parents:
        parser.error("--out 必须位于安装包之外")
    transparent_dir = out_root / "transparent"
    white_dir = out_root / "white"

    try:
        inputs = discover_inputs(source, args.include_duplicates)
    except ExtractionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    try:
        out_root.mkdir(parents=True, exist_ok=False)
        transparent_dir.mkdir()
        white_dir.mkdir()
    except OSError as exc:
        print(f"错误: 无法创建新输出目录（请勿复用旧目录）: {exc}", file=sys.stderr)
        return 2

    print(
        f"输入 {len(inputs)} 张 | 画布 {canvas_size[0]}x{canvas_size[1]} "
        f"| padding {padding:.0%} | mode {args.mode} "
        f"| 去注解 {'否' if args.no_remove_annotations else '是'}"
    )

    registry: dict[str, int] = {}
    entries: list[dict] = []
    failures: list[tuple[Path, Exception]] = []

    for index, path in enumerate(inputs, start=1):
        stem = unique_stem(path.stem, registry)
        try:
            transparent, white, used_mode, removed = process_image(
                path,
                canvas_size,
                padding,
                args.mode,
                not args.no_remove_annotations,
                out_root,
            )
            transparent_path = transparent_dir / f"{stem}_透明底.png"
            white_path = white_dir / f"{stem}_白底.png"
            transparent.save(transparent_path, optimize=True)
            white.save(white_path, optimize=True)
            print(
                f"[{index}/{len(inputs)}] {path.name} → mode={used_mode} "
                f"| 移除注解组件 {removed} 个"
            )
            if args.contact_sheet:
                entries.append(
                    {
                        "name": path.name,
                        "original": image_thumbnail(path),
                        "white": white.copy(),
                    }
                )
        except ExtractionError as exc:
            failures.append((path, exc))
            print(f"[{index}/{len(inputs)}] {path.name} ✗ {exc}", file=sys.stderr)
        except OSError as exc:
            failures.append((path, exc))
            print(f"[{index}/{len(inputs)}] {path.name} ✗ 文件读写失败: {exc}", file=sys.stderr)

    if args.contact_sheet and entries:
        build_contact_sheet(entries, out_root / "contrast_sheet.png")

    print(
        f"\n完成: 成功 {len(inputs) - len(failures)} / 共 {len(inputs)}"
        f"；输出目录 {out_root}"
    )
    if failures:
        for path, exc in failures:
            print(f"  失败 {path.name}: {exc}", file=sys.stderr)
        return 1
    return 0


def image_thumbnail(path: Path) -> Image.Image:
    """对比图用的小图（避免把整张大图常驻内存）。"""
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened)
        image.load()
        thumbnail = image.convert("RGBA")
        thumbnail.thumbnail((760, 1000), Image.Resampling.LANCZOS)
        return thumbnail


if __name__ == "__main__":
    sys.exit(main())
