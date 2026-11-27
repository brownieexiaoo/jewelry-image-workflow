#!/usr/bin/env python3
"""Manifest-driven review grids. Requires Python 3.10+ and Pillow.

All manifest/image/output paths are relative to --workspace; --font may also be
an absolute system font file. Missing images must be explicit JSON null values
unless `allow_missing` is true.

Manifest fields (all optional except columns/rows):
  title         画板主标题（默认「图片验收对比板」）
  subtitle      副标题；省略时自动显示「已就绪 X/Y」
  footer        底部 QC 验收说明行（对比板与店铺流预览共用）
  fit_mode      cover（默认，3:4 满幅居中裁切）| contain（等比缩放留白居中）
  card_size     [宽, 高]，默认 [360, 480]
  allow_missing 布尔值；true 时缺失文件渲染浅灰占位卡而不是报错
  columns       标签字符串，或 {"label": "...", "accent": "#RRGGBB"}
  rows          {"label": "...", "subtitle": "...", "images": [...]}
  feed_groups   {"label": "...", "subtitle": "...", "images": [...]}；
                images 元素为路径、null，或 {"path", "caption", "meta"}
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile

from PIL import Image, ImageDraw, ImageFont, ImageOps

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
FONT_CANDIDATES = (
    '/System/Library/Fonts/Hiragino Sans GB.ttc',
    '/System/Library/Fonts/PingFang.ttc',
    '/System/Library/Fonts/Supplemental/Arial Unicode.ttf',
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    'C:/Windows/Fonts/msyh.ttc',
)
DEFAULT_TITLE = '图片验收对比板'
FEED_TITLE = '店铺流预览 · 双列网格'
CARD_W, CARD_H, GAP, MARGIN = 360, 480, 20, 30
LABEL_W, HEADER_H = 220, 140
FOOTER_H = 44
FEED_HEADER_H, FEED_FOOTER_H, FEED_RADIUS = 200, 92, 14
FIT_MODES = ('cover', 'contain')

WHITE = (255, 255, 255)
BORDER = (224, 224, 224)
PLACEHOLDER_FILL = (242, 242, 242)
PLACEHOLDER_LABEL = (150, 150, 150)
TEXT_DARK = (38, 38, 38)
TEXT_MUTED = (120, 120, 120)
TEXT_FAINT = (158, 158, 158)
FEED_CANVAS = (245, 245, 245)

_FONT_CACHE: dict[tuple[str, int, bool], ImageFont.ImageFont] = {}


# ---------------------------------------------------------------------------
# 字体
# ---------------------------------------------------------------------------


class FontSet:
    """One resolved font file; each size/bold pair is loaded once and cached."""

    def __init__(self, path: Path):
        self.path = path

    def at(self, size: int, bold: bool = False) -> ImageFont.ImageFont:
        key = (str(self.path), int(size), bool(bold))
        font = _FONT_CACHE.get(key)
        if font is None:
            font = self._load(int(size), bool(bold))
            _FONT_CACHE[key] = font
        return font

    def _load(self, size: int, bold: bool) -> ImageFont.ImageFont:
        if bold and self.path.suffix.lower() == '.ttc':
            try:
                return ImageFont.truetype(str(self.path), size, index=1)  # W6 粗体面
            except (OSError, ValueError):
                pass  # 该 ttc 没有粗体面时安全回退到正文
        return ImageFont.truetype(str(self.path), size)


def load_font(root: Path, supplied: str | None) -> FontSet:
    if supplied:
        path = Path(supplied)
        if not path.is_absolute():
            path = relative_path(root, supplied)
        chosen = FontSet(path.resolve(strict=True))
        chosen.at(22)  # 立即验证字体可读，避免渲染到一半才失败
        return chosen
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            chosen = FontSet(Path(candidate))
            chosen.at(22)
            return chosen
    raise ValueError('未找到中文字体；请用 --font 指定支持中文的 TTF/TTC/OTF 文件')


def font_px(font: ImageFont.ImageFont, fallback: int) -> int:
    return int(getattr(font, 'size', fallback))


def fit_font(draw, text: str, max_width: int, fonts: FontSet | None,
             start_size: int = 22, min_size: int = 12, bold: bool = False):
    """逐步收缩字号直到单行文本放得下。"""
    if fonts is None:
        return None
    size = start_size
    while size > min_size:
        font = fonts.at(size, bold)
        if draw.textlength(text, font=font) <= max_width:
            return font
        size -= 1
    return fonts.at(min_size, bold)


def wrap_text(draw, text: str, font, max_width: int) -> list[str]:
    """按字符宽度换行（中文逐字、西文逐字符，够用且不依赖分词库）。"""
    lines: list[str] = []
    current = ''
    for char in text:
        if char == '\n':
            lines.append(current)
            current = ''
            continue
        candidate = current + char
        if current and draw.textlength(candidate, font=font) > max_width:
            lines.append(current)
            current = char
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines or ['']


def truncate_lines(draw, text: str, font, max_width: int, max_lines: int) -> list[str]:
    lines = wrap_text(draw, text, font, max_width)
    if len(lines) <= max_lines:
        return lines
    head = lines[:max_lines]
    tail = head[-1]
    while tail and draw.textlength(tail + '…', font=font) > max_width:
        tail = tail[:-1]
    head[-1] = tail + '…'
    return head


def label(canvas, text, box, font, *, size=22, bold=False, fill=TEXT_DARK,
          align='left', valign='top', min_size=None) -> None:
    """Draw wrapped, auto-shrinking text inside box; clipped with an ellipsis."""
    if font is None:
        return
    draw = ImageDraw.Draw(canvas)
    left, top, width, height = box
    floor = min_size if min_size is not None else max(10, size - 8)
    chosen = fit_font(draw, text, width, font, size, floor, bold)
    step = font_px(chosen, size) + 6
    lines = truncate_lines(draw, text, chosen, width, max(1, height // step))
    y = top if valign == 'top' else top + max(0, (height - len(lines) * step) // 2)
    x = left if align == 'left' else left + width // 2
    anchor = ('l' if align == 'left' else 'm') + 'a'
    for line in lines:
        draw.text((x, y), line, font=chosen, fill=fill, anchor=anchor)
        y += step


# ---------------------------------------------------------------------------
# 图像工具
# ---------------------------------------------------------------------------


def no_symlinks(path: Path) -> None:
    for part in (path, *path.parents):
        if part.is_symlink():
            raise ValueError(f'不允许符号链接：{part}')


def relative_path(root: Path, value: str, *, output: bool = False) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError('路径必须是非空相对路径')
    rel = Path(value)
    if rel.is_absolute() or '..' in rel.parts or rel == Path('.'):
        raise ValueError(f'路径必须位于工作区内：{value}')
    path = root / rel
    if output:
        no_symlinks(path)
    if not path.resolve().is_relative_to(root):
        raise ValueError(f'路径越界：{value}')
    return path


def load_image(path: Path) -> Image.Image:
    """读取图片，应用 EXIF 方向，并把透明像素压到白底后转 RGB。"""
    with Image.open(path) as raw:
        image = ImageOps.exif_transpose(raw)
        image.load()
        has_alpha = image.mode in ('RGBA', 'LA') or (
            image.mode == 'P' and 'transparency' in image.info
        )
        if has_alpha:
            rgba = image.convert('RGBA')
            background = Image.new('RGBA', rgba.size, WHITE + (255,))
            background.alpha_composite(rgba)
            return background.convert('RGB')
        return image.convert('RGB')


def fit_cover(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """等比缩放后居中裁切，填满目标矩形且不变形。"""
    target_w, target_h = size
    source_w, source_h = image.size
    if source_w <= 0 or source_h <= 0:
        return Image.new('RGB', size, PLACEHOLDER_FILL)

    scale = max(target_w / source_w, target_h / source_h)
    resized_w = max(target_w, round(source_w * scale))
    resized_h = max(target_h, round(source_h * scale))
    resized = image.resize((resized_w, resized_h), Image.Resampling.LANCZOS)

    left = (resized_w - target_w) // 2
    top = (resized_h - target_h) // 2
    return resized.crop((left, top, left + target_w, top + target_h))


def fit_contain(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """等比缩放后白底居中留白，完整保留整张图。"""
    target_w, target_h = size
    source_w, source_h = image.size
    if source_w <= 0 or source_h <= 0:
        return Image.new('RGB', size, PLACEHOLDER_FILL)

    scale = min(target_w / source_w, target_h / source_h)
    resized = image.resize(
        (max(1, round(source_w * scale)), max(1, round(source_h * scale))),
        Image.Resampling.LANCZOS,
    )
    canvas = Image.new('RGB', size, WHITE)
    canvas.paste(resized, ((target_w - resized.width) // 2, (target_h - resized.height) // 2))
    return canvas


def fit_image(image: Image.Image, size: tuple[int, int], mode: str) -> Image.Image:
    return fit_contain(image, size) if mode == 'contain' else fit_cover(image, size)


def draw_placeholder(canvas, text: str, box: tuple[int, int, int, int],
                     font: FontSet | None) -> None:
    """在 box 内画浅灰占位卡与居中的占位文案。"""
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    draw = ImageDraw.Draw(canvas)
    draw.rectangle(box, fill=PLACEHOLDER_FILL)
    if font is None:
        return
    inner = max(20, width - 36)
    chosen = fit_font(draw, text, inner, font, 22, 13)
    lines = truncate_lines(draw, text, chosen, inner, 2)
    step = font_px(chosen, 22) + 8
    y = top + height // 2 - (len(lines) - 1) * step // 2
    for line in lines:
        draw.text((left + width // 2, y), line, font=chosen, fill=PLACEHOLDER_LABEL, anchor='ma')
        y += step


def draw_border(canvas, box: tuple[int, int, int, int]) -> None:
    left, top, right, bottom = box
    ImageDraw.Draw(canvas).rectangle((left, top, right - 1, bottom - 1), outline=BORDER, width=1)


def rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    radius = max(0, min(radius, size[0] // 2 - 1, size[1] // 2 - 1))
    mask = Image.new('L', size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return mask


def top_rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    radius = max(0, min(radius, size[0] // 2 - 1, size[1] // 2 - 1))
    mask = Image.new('L', size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    draw.rectangle((0, radius, size[0] - 1, size[1] - 1), fill=255)
    return mask


# ---------------------------------------------------------------------------
# manifest
# ---------------------------------------------------------------------------


def accent_color(value) -> tuple[int, int, int] | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('accent 必须是 #RRGGBB 颜色')
    text = value.strip().lstrip('#')
    if len(text) == 3:
        text = ''.join(char * 2 for char in text)
    if len(text) != 6 or any(char not in '0123456789abcdefABCDEF' for char in text):
        raise ValueError(f'accent 必须是 #RRGGBB 颜色：{value}')
    return tuple(int(text[index:index + 2], 16) for index in (0, 2, 4))


def column_spec(value) -> dict:
    if isinstance(value, str):
        if not value.strip():
            raise ValueError('columns 必须是非空标签列表')
        return {'label': value, 'accent': None}
    if isinstance(value, dict):
        text = value.get('label')
        if not isinstance(text, str) or not text.strip():
            raise ValueError('每列必须有非空 label')
        return {'label': text, 'accent': accent_color(value.get('accent'))}
    raise ValueError('columns 必须是标签字符串或 {"label", "accent"} 对象')


def image_cell(root: Path, value, allow_missing: bool) -> dict:
    """把一处图位归一化为 {file, placeholder, caption, meta}。"""
    if value is None:
        return {'file': None, 'placeholder': '待生成', 'caption': None, 'meta': None}
    if isinstance(value, str):
        path_text, placeholder = value, None
    elif isinstance(value, dict):
        path_text = value.get('path')
        placeholder = value.get('placeholder')
        if placeholder is not None and not isinstance(placeholder, str):
            raise ValueError('placeholder 必须是字符串')
        for key in ('caption', 'meta'):
            extra = value.get(key)
            if extra is not None and not isinstance(extra, str):
                raise ValueError(f'{key} 必须是字符串')
    else:
        raise ValueError('图片必须是路径、null 或 {"path", "placeholder"} 对象')
    if not isinstance(path_text, str) or not path_text.strip():
        raise ValueError('图片对象必须包含非空 path')

    path = relative_path(root, path_text)
    if path.is_file():
        file = path
    elif allow_missing:
        file = None
    else:
        raise ValueError(f'素材不存在（空位请用 null，或设置 allow_missing=true）：{path_text}')

    if placeholder is None:
        placeholder = f'待生成: {Path(path_text).stem}' if file is None else None
    extra = value if isinstance(value, dict) else {}
    return {
        'file': file,
        'placeholder': placeholder,
        'caption': extra.get('caption'),
        'meta': extra.get('meta'),
    }


def read_manifest(root: Path, manifest: str) -> dict:
    with relative_path(root, manifest).open(encoding='utf-8') as source:
        data = json.load(source)
    if not isinstance(data, dict):
        raise ValueError('manifest 必须是对象')

    fit_mode = data.get('fit_mode', 'cover')
    if fit_mode not in FIT_MODES:
        raise ValueError('fit_mode 必须是 cover 或 contain')
    card_size = data.get('card_size', [CARD_W, CARD_H])
    if (not isinstance(card_size, (list, tuple)) or len(card_size) != 2
            or not all(isinstance(x, int) and not isinstance(x, bool) and x > 0 for x in card_size)):
        raise ValueError('card_size 必须是两个正整数，如 [360, 480]')
    allow_missing = data.get('allow_missing', False)
    if not isinstance(allow_missing, bool):
        raise ValueError('allow_missing 必须是布尔值')
    for key in ('title', 'subtitle', 'footer'):
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f'{key} 必须是字符串')

    raw_columns, raw_rows = data.get('columns'), data.get('rows')
    if not isinstance(raw_columns, list) or not raw_columns:
        raise ValueError('columns 必须是非空标签列表')
    columns = [column_spec(item) for item in raw_columns]
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError('rows 必须是非空列表')

    rows = []
    for item in raw_rows:
        if not isinstance(item, dict) or not isinstance(item.get('label'), str) or not item['label'].strip():
            raise ValueError('每行必须有非空 label')
        subtitle = item.get('subtitle')
        if subtitle is not None and not isinstance(subtitle, str):
            raise ValueError('row subtitle 必须是字符串')
        images = item.get('images')
        if not isinstance(images, list) or not images:
            raise ValueError('images 必须是非空列表')
        if len(images) != len(columns):
            raise ValueError('每行 images 数量必须与 columns 一致')
        rows.append({
            'label': item['label'],
            'subtitle': subtitle,
            'images': [image_cell(root, value, allow_missing) for value in images],
        })

    raw_groups = data.get('feed_groups', [])
    if not isinstance(raw_groups, list):
        raise ValueError('feed_groups 必须是列表')
    groups = []
    for item in raw_groups:
        if not isinstance(item, dict) or not isinstance(item.get('label'), str) or not item['label'].strip():
            raise ValueError('每行/组必须有非空 label')
        subtitle = item.get('subtitle')
        if subtitle is not None and not isinstance(subtitle, str):
            raise ValueError('组副标题必须是字符串')
        images = item.get('images')
        if not isinstance(images, list) or not images:
            raise ValueError('images 必须是非空列表')
        groups.append({
            'label': item['label'],
            'subtitle': subtitle,
            'images': [image_cell(root, value, allow_missing) for value in images],
        })

    ready = sum(1 for row in rows for cell in row['images'] if cell['file'])
    total = len(rows) * len(columns)
    subtitle = data.get('subtitle')
    if subtitle is None:
        subtitle = f'已就绪 {ready}/{total}'
        if ready < total:
            subtitle += ' · 灰卡为待生成占位'
        subtitle += ' · 卡面' + ('满幅裁切' if fit_mode == 'cover' else '等比留白')

    return {
        'title': data.get('title') or DEFAULT_TITLE,
        'subtitle': subtitle,
        'footer': data.get('footer') or None,
        'fit_mode': fit_mode,
        'card_size': (card_size[0], card_size[1]),
        'allow_missing': allow_missing,
        'columns': columns,
        'rows': rows,
        'feed_groups': groups,
    }


# ---------------------------------------------------------------------------
# 对比板
# ---------------------------------------------------------------------------


def paste_card(canvas, cell, x: int, y: int, font, fit_mode: str,
               card_size: tuple[int, int]) -> None:
    card = Image.new('RGB', card_size, WHITE)
    if cell is None or cell['file'] is None:
        text = cell['placeholder'] if cell and cell.get('placeholder') else '待生成'
        draw_placeholder(card, text, (0, 0, card_size[0], card_size[1]), font)
    else:
        card.paste(fit_image(load_image(cell['file']), card_size, fit_mode), (0, 0))
    draw_border(card, (0, 0, card_size[0], card_size[1]))
    canvas.paste(card, (x, y))


def review_grid(root, data, font):
    columns, rows = data['columns'], data['rows']
    card_w, card_h = data['card_size']
    fit_mode = data['fit_mode']
    width = MARGIN * 2 + LABEL_W + len(columns) * (card_w + GAP)
    grid_h = len(rows) * card_h + (len(rows) - 1) * GAP
    height = HEADER_H + grid_h + (FOOTER_H if data['footer'] else MARGIN)
    canvas = Image.new('RGB', (width, height), WHITE)
    content = width - 2 * MARGIN

    label(canvas, data['title'], (MARGIN, 18, content, 40), font,
          size=34, bold=True, align='center', min_size=22)
    if data['subtitle']:
        label(canvas, data['subtitle'], (MARGIN, 62, content, 24), font,
              size=18, align='center', fill=TEXT_MUTED, min_size=14)

    for index, column in enumerate(columns):
        left = MARGIN + LABEL_W + index * (card_w + GAP)
        accent = column['accent']
        label(canvas, column['label'], (left, 92, card_w, 28), font,
              size=22, bold=accent is not None, align='center', min_size=14,
              fill=TEXT_DARK if accent else TEXT_MUTED)
        if accent:
            center = left + card_w // 2
            ImageDraw.Draw(canvas).rectangle(
                (center - 24, HEADER_H - 14, center + 24, HEADER_H - 13), fill=accent)

    for index, row in enumerate(rows):
        top = HEADER_H + index * (card_h + GAP)
        label_px = font_px(font.at(24, True), 24) if font is not None else 24
        sub_px = font_px(font.at(17), 17) if font is not None else 17
        block = label_px + (12 + sub_px if row['subtitle'] else 0)
        block_top = top + (card_h - block) // 2
        label(canvas, row['label'], (MARGIN, block_top, LABEL_W - GAP - 4, label_px + 8), font,
              size=24, bold=True, min_size=14)
        if row['subtitle']:
            label(canvas, row['subtitle'],
                  (MARGIN, block_top + label_px + 12, LABEL_W - GAP - 4, sub_px + 8), font,
                  size=17, fill=TEXT_MUTED, min_size=13)
        for col, cell in enumerate(row['images']):
            paste_card(canvas, cell, MARGIN + LABEL_W + col * (card_w + GAP), top,
                       font, fit_mode, data['card_size'])

    if data['footer']:
        label(canvas, data['footer'], (MARGIN, HEADER_H + grid_h + 14, content, 24), font,
              size=16, fill=TEXT_FAINT, min_size=12)
    return canvas


# ---------------------------------------------------------------------------
# 小红书店铺流预览
# ---------------------------------------------------------------------------


def render_feed_card(item, card_size: tuple[int, int], fit_mode: str, font):
    """单张小红书笔记卡：3:4 圆角封面 + 白色信息区（标题 + 元信息）。"""
    card_w, card_h = card_size
    total_h = card_h + FEED_FOOTER_H
    if item is None or item['file'] is None:
        text = item['placeholder'] if item and item.get('placeholder') else '待生成'
        area = Image.new('RGB', (card_w, card_h), PLACEHOLDER_FILL)
        draw_placeholder(area, text, (0, 0, card_w, card_h), font)
    else:
        area = fit_image(load_image(item['file']), (card_w, card_h), fit_mode)

    card = Image.new('RGB', (card_w, total_h), WHITE)
    card.paste(area, (0, 0), top_rounded_mask((card_w, card_h), FEED_RADIUS))
    ImageDraw.Draw(card).line((0, card_h, card_w - 1, card_h), fill=(244, 244, 244))

    caption = item.get('caption') if item else None
    meta = item.get('meta') if item else None
    if caption:
        label(card, caption, (12, card_h + 12, card_w - 24, 46), font, size=16, min_size=12)
    if meta:
        label(card, meta, (12, card_h + FEED_FOOTER_H - 24, card_w - 24, 18), font,
              size=12, fill=TEXT_FAINT, min_size=10)
    return card


def feed_preview(root, groups, font, *, footer=None, fit_mode='cover',
                 card_size=(CARD_W, CARD_H)):
    if not groups:
        raise ValueError('feed_groups 不能为空')
    card_w, card_h = card_size
    pitch = card_h + FEED_FOOTER_H
    group_w = 2 * card_w + GAP
    width = MARGIN * 2 + len(groups) * group_w + (len(groups) - 1) * GAP
    row_count = max((len(group['images']) + 1) // 2 for group in groups)
    body_h = row_count * pitch + (row_count - 1) * GAP
    body_top = FEED_HEADER_H
    height = body_top + body_h + (FOOTER_H if footer else MARGIN)

    canvas = Image.new('RGB', (width, height), FEED_CANVAS)
    label(canvas, FEED_TITLE, (MARGIN, 24, width - 2 * MARGIN, 40), font,
          size=30, bold=True, align='center', min_size=20)

    for index, group in enumerate(groups):
        left = MARGIN + index * (group_w + GAP)
        label(canvas, group['label'], (left, 92, group_w, 30), font,
              size=24, bold=True, min_size=16)
        if group['subtitle']:
            label(canvas, group['subtitle'], (left, 130, group_w, 22), font,
                  size=16, fill=TEXT_MUTED, min_size=12)

        slots = (len(group['images']) + 1) // 2 * 2  # 补齐成双列，末位留占位卡
        for slot in range(slots):
            item = group['images'][slot] if slot < len(group['images']) else None
            x = left + (slot % 2) * (card_w + GAP)
            y = body_top + (slot // 2) * (pitch + GAP)
            card = render_feed_card(item, card_size, fit_mode, font)
            canvas.paste(card, (x, y), rounded_mask(card.size, FEED_RADIUS))

    if footer:
        label(canvas, footer, (MARGIN, body_top + body_h + 14, width - 2 * MARGIN, 24), font,
              size=16, fill=TEXT_FAINT, min_size=12)
    return canvas


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------


def build(workspace, manifest, out, font=None):
    root = Path(workspace).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError('workspace 必须是目录')
    destination = relative_path(root, out, output=True)
    if destination.is_relative_to(PACKAGE_ROOT) or PACKAGE_ROOT.is_relative_to(destination):
        raise ValueError('禁止向安装包目录写入')
    if destination.exists():
        raise ValueError('输出目录已存在，请选择新目录')
    data = read_manifest(root, manifest)
    chosen_font = load_font(root, font)
    claimed = False
    try:
        with tempfile.TemporaryDirectory(prefix='.review-grid-', dir=root) as staging:
            staging = Path(staging)
            review_grid(root, data, chosen_font).save(staging / 'review_grid.png')
            if data['feed_groups']:
                feed_preview(root, data['feed_groups'], chosen_font,
                             footer=data['footer'], fit_mode=data['fit_mode'],
                             card_size=data['card_size']).save(staging / 'feed_preview.png')
            no_symlinks(destination.parent)
            destination.parent.mkdir(parents=True, exist_ok=True)
            no_symlinks(destination)
            destination.mkdir()  # Exclusive claim; never replace an existing directory.
            claimed = True
            for output in staging.iterdir():
                output.rename(destination / output.name)
    except BaseException:
        if claimed:
            shutil.rmtree(destination)
        raise
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True)
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--font', help='中文字体文件；相对路径以工作区为准，也可用绝对路径')
    args = parser.parse_args(argv)
    try:
        destination = build(args.workspace, args.manifest, args.out, args.font)
    except (OSError, ValueError, TypeError, Image.DecompressionBombError) as error:
        print(f'错误：{error}', file=sys.stderr)
        return 1
    print(f'输出：{destination}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
