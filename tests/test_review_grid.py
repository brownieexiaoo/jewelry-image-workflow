"""Run manually: python3 -m unittest discover -s tests -p test_review_grid.py

Pillow is required. Rendering tests stub labels to avoid depending on a host CJK
font; the real CLI requires a Chinese font (auto-detected or --font).
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

spec = importlib.util.spec_from_file_location(
    'build_review_grid', Path(__file__).resolve().parents[1] / 'scripts/build_review_grid.py')
grid = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grid)


class ReviewGridTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        Image.new('RGB', (200, 100), 'red').save(self.root / 'wide.png')
        Image.new('RGB', (100, 200), 'blue').save(self.root / 'tall.png')
        self.data = {
            'columns': ['白底板', '风格 A'],
            'rows': [{'label': '任意 SKU / 图位 / v002', 'images': ['wide.png', None]}],
            'feed_groups': [
                {'label': '风格 A', 'images': ['wide.png', 'tall.png', 'wide.png']},
                {'label': '风格 B', 'images': ['tall.png']},
            ],
        }
        self.write_manifest()
        self.font = patch.object(grid, 'load_font', return_value=None)
        self.labels = patch.object(grid, 'label')
        self.font.start()
        self.label_mock = self.labels.start()
        self.addCleanup(self.font.stop)
        self.addCleanup(self.labels.stop)

    def write_manifest(self):
        (self.root / 'manifest.json').write_text(json.dumps(self.data), encoding='utf-8')

    def build(self, out='results/new'):
        return grid.build(self.root, 'manifest.json', out)

    def label_texts(self):
        return [call.args[1] for call in self.label_mock.call_args_list]

    def test_outputs_aspect_ratio_and_independent_group_order(self):
        out = self.build()
        with Image.open(out / 'review_grid.png') as board:
            x = grid.MARGIN + grid.LABEL_W
            # 默认 cover：宽幅图满幅居中裁切填满 3:4 卡面，顶部也是图
            self.assertEqual(board.getpixel((x + 150, grid.HEADER_H + 10)), (255, 0, 0))
            self.assertEqual(board.getpixel((x + 150, grid.HEADER_H + 200)), (255, 0, 0))
            # 卡与卡之间仍是画布留白
            gap_x = x + grid.CARD_W + grid.GAP // 2
            self.assertEqual(board.getpixel((gap_x, grid.HEADER_H + 200)), (255, 255, 255))
        with Image.open(out / 'feed_preview.png') as feed:
            left = grid.MARGIN + 2 * (grid.CARD_W + grid.GAP)
            self.assertEqual(feed.getpixel((left + 150, 380)), (0, 0, 255))
            self.assertEqual(feed.getpixel((left + grid.CARD_W + grid.GAP + 150, 380)), (242, 242, 242))

    def test_cover_and_contain_modes(self):
        out = self.build('results/cover')
        with Image.open(out / 'review_grid.png') as board:
            x = grid.MARGIN + grid.LABEL_W
            self.assertEqual(board.getpixel((x + 150, grid.HEADER_H + 10)), (255, 0, 0))

        self.data['fit_mode'] = 'contain'
        self.data['card_size'] = [320, 400]
        self.write_manifest()
        out = self.build('results/contain')
        with Image.open(out / 'review_grid.png') as board:
            self.assertEqual(board.size, (
                2 * grid.MARGIN + grid.LABEL_W + 2 * (320 + grid.GAP),
                grid.HEADER_H + 400 + grid.MARGIN))
            x = grid.MARGIN + grid.LABEL_W
            # contain：等比缩小后白底居中留白，200×100 缩到 320×160，上下留白
            self.assertEqual(board.getpixel((x + 160, grid.HEADER_H + 20)), (255, 255, 255))
            self.assertEqual(board.getpixel((x + 160, grid.HEADER_H + 200)), (255, 0, 0))

    def test_placeholders_for_null_and_allow_missing(self):
        self.data['rows'][0]['images'] = [None, {'path': 'missing.png', 'placeholder': '待生成: 自定义'}]
        self.data['allow_missing'] = True
        self.write_manifest()
        data = grid.read_manifest(self.root, 'manifest.json')
        cells = data['rows'][0]['images']
        self.assertIsNone(cells[0]['file'])
        self.assertIsNone(cells[1]['file'])
        self.assertEqual(cells[0]['placeholder'], '待生成')
        self.assertEqual(cells[1]['placeholder'], '待生成: 自定义')
        self.assertIn('已就绪 0/2', data['subtitle'])

        out = self.build()
        with Image.open(out / 'review_grid.png') as board:
            x = grid.MARGIN + grid.LABEL_W
            for column in range(2):
                left = x + column * (grid.CARD_W + grid.GAP)
                self.assertEqual(board.getpixel((left + 150, grid.HEADER_H + 200)), (242, 242, 242))

        del self.data['allow_missing']
        self.write_manifest()
        with self.assertRaises(ValueError):
            self.build('results/strict')

    def test_custom_text_accent_and_row_subtitle(self):
        self.data.update({
            'title': '自定义验收板',
            'subtitle': '自定义副标题',
            'footer': 'QC：比例 · 佩戴 · 材质',
            'columns': ['白底板', {'label': '风格 A', 'accent': '#8FA383'}],
            'rows': [{
                'label': '任意 SKU',
                'subtitle': '贴耳耳钉 · 21×29mm',
                'images': ['wide.png', None],
            }],
        })
        self.write_manifest()
        out = self.build()
        texts = self.label_texts()
        for expected in ('自定义验收板', '自定义副标题', 'QC：比例 · 佩戴 · 材质',
                         '任意 SKU', '贴耳耳钉 · 21×29mm', '风格 A'):
            self.assertIn(expected, texts)
        with Image.open(out / 'review_grid.png') as board:
            accented = grid.MARGIN + grid.LABEL_W + grid.CARD_W + grid.GAP + grid.CARD_W // 2
            self.assertEqual(board.getpixel((accented, grid.HEADER_H - 14)), (143, 163, 131))
            self.assertEqual(board.getpixel((accented, grid.HEADER_H - 13)), (143, 163, 131))
            plain = grid.MARGIN + grid.LABEL_W + grid.CARD_W // 2
            self.assertEqual(board.getpixel((plain, grid.HEADER_H - 14)), (255, 255, 255))

    def test_rounded_xhs_feed_cards(self):
        self.data['feed_groups'] = [
            {'label': '风格 A', 'subtitle': '自然光生活感',
             'images': ['wide.png', {'path': 'tall.png', 'caption': '标题一', 'meta': '赞 12'}]},
            {'label': '风格 B', 'images': [{'path': 'wide.png', 'caption': '标题二'}]},
        ]
        self.data['footer'] = '灰卡 = 待生成'
        self.write_manifest()
        out = self.build()
        self.assertTrue((out / 'feed_preview.png').is_file())
        with Image.open(out / 'feed_preview.png') as feed:
            self.assertEqual(feed.getpixel((2, 2)), (245, 245, 245))
            left, top = grid.MARGIN, grid.FEED_HEADER_H
            # 圆角裁掉卡角，露出浅灰画布
            self.assertEqual(feed.getpixel((left, top)), (245, 245, 245))
            # 对象格式图片照常渲染，白底信息区保持纯白
            second = left + grid.CARD_W + grid.GAP
            self.assertEqual(feed.getpixel((second + 180, top + 100)), (0, 0, 255))
            self.assertEqual(feed.getpixel((left + 100, top + grid.CARD_H + 30)), (255, 255, 255))
        texts = self.label_texts()
        for expected in ('风格 A', '自然光生活感', '标题一', '赞 12', '标题二', '灰卡 = 待生成'):
            self.assertIn(expected, texts)

    def test_optional_feed_and_no_overwrite(self):
        del self.data['feed_groups']
        self.write_manifest()
        out = self.build()
        self.assertFalse((out / 'feed_preview.png').exists())
        with self.assertRaises(ValueError):
            self.build()
        self.assertTrue((out / 'review_grid.png').is_file())

    def test_reject_bad_paths(self):
        for out in ('../escape', str(self.root / 'absolute'), '.'):
            with self.subTest(out=out), self.assertRaises(ValueError):
                self.build(out)
        for value in ('../outside.png', str(self.root / 'wide.png'), 'missing.png'):
            self.data['rows'][0]['images'][0] = value
            self.write_manifest()
            with self.subTest(image=value), self.assertRaises(ValueError):
                self.build()
        self.assertFalse((self.root / 'results').exists())

    def test_internal_and_external_links(self):
        alias = self.root / 'alias.png'
        alias.symlink_to(self.root / 'wide.png')
        self.data['rows'][0]['images'][0] = 'alias.png'
        self.write_manifest()
        self.assertTrue((self.build() / 'review_grid.png').exists())
        alias.unlink()
        alias.symlink_to(Path(__file__).resolve())
        with self.assertRaises(ValueError):
            self.build('other-output')
        (self.root / 'linked').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.build('linked/output')

    def test_concurrent_versions_share_a_new_parent(self):
        ready = Barrier(2)
        mkdir = Path.mkdir
        def simultaneous_mkdir(path, *args, **kwargs):
            if path == self.root / 'results':
                ready.wait(timeout=5)
            return mkdir(path, *args, **kwargs)
        with patch.object(Path, 'mkdir', simultaneous_mkdir), ThreadPoolExecutor(2) as pool:
            outputs = list(pool.map(self.build, ['results/v1', 'results/v2']))
        self.assertTrue(all((out / 'review_grid.png').is_file() for out in outputs))

    def test_linked_fonts(self):
        self.font.stop()
        font = self.root / 'regular.ttf'
        font.touch()
        alias = self.root / 'alias.ttf'
        alias.symlink_to(font)
        with patch.object(grid.ImageFont, 'truetype') as loader:
            for supplied in (alias.name, str(alias)):
                grid.load_font(self.root, supplied)
                loader.assert_called_with(str(font), 22)
            alias.unlink()
            alias.symlink_to(Path(__file__).resolve())
            with self.assertRaises(ValueError):
                grid.load_font(self.root, alias.name)

    def test_reject_package_output(self):
        with patch.object(grid, 'PACKAGE_ROOT', self.root / 'installation'):
            with self.assertRaises(ValueError):
                self.build('installation/output')

    def test_invalid_schema_and_corrupt_image_leave_no_output(self):
        self.data['rows'][0]['images'] = [None]
        self.write_manifest()
        with self.assertRaises(ValueError):
            self.build()
        self.data['rows'][0]['images'] = ['broken.png', None]
        self.write_manifest()
        (self.root / 'broken.png').write_bytes(b'not an image')
        with self.assertRaises(OSError):
            self.build()
        self.assertFalse((self.root / 'results').exists())
        self.assertEqual(list(self.root.glob('.review-grid-*')), [])

    def test_feed_failure_discards_review_already_rendered(self):
        with patch.object(grid, 'feed_preview', side_effect=OSError('save failed')):
            with self.assertRaises(OSError):
                self.build()
        self.assertFalse((self.root / 'results').exists())
        self.assertEqual(list(self.root.glob('.review-grid-*')), [])


if __name__ == '__main__':
    unittest.main()
