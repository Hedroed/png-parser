import struct
import unittest
import zlib
from io import BytesIO
from unittest.mock import patch

from PIL import Image as PilImage

import pngparser
from pngparser.imagedata import apply_filter, undo_filter
from pngparser.utils import BitArray


def _make_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xffffffff
    return struct.pack('>I', len(data)) + chunk_type + data + struct.pack('>I', crc)


def _make_png(width: int, height: int, bit_depth: int, color_type: int,
              raw_rows: bytes, palette=None, interlace: int = 0) -> bytes:
    buf = b'\x89PNG\r\n\x1a\n'
    ihdr = struct.pack('>IIBBBBB', width, height, bit_depth, color_type, 0, 0, interlace)
    buf += _make_chunk(b'IHDR', ihdr)
    if palette is not None:
        buf += _make_chunk(b'PLTE', palette)
    buf += _make_chunk(b'IDAT', zlib.compress(raw_rows))
    buf += _make_chunk(b'IEND', b'')
    return buf


class TestBitArray(unittest.TestCase):

    def test_drains_remaining_bits_in_last_byte(self):
        self.assertEqual(list(BitArray(b'\x12', 4)), [1, 2])
        self.assertEqual(list(BitArray(b'\xab\xcd', 4)), [0xa, 0xb, 0xc, 0xd])
        self.assertEqual(list(BitArray(b'\x1b', 2)), [0, 1, 2, 3])
        self.assertEqual(list(BitArray(b'\xa5', 1)), [1, 0, 1, 0, 0, 1, 0, 1])
        self.assertEqual(list(BitArray(b'\x01\x02\x03', 8)), [1, 2, 3])
        self.assertEqual(list(BitArray(b'\x01\x02\xff\x00', 16)), [0x0102, 0xff00])
        self.assertEqual(list(BitArray(b'', 4)), [])


class TestImageDataBitDepths(unittest.TestCase):

    def _capture_shown_image(self, img):
        captured = {}

        def fake_show(self):
            captured['mode'] = self.mode
            captured['size'] = self.size
            captured['pixels'] = list(self.getdata())

        with patch.object(PilImage.Image, 'show', fake_show):
            img.show()
        return captured

    def test_pal1_scanlines_and_padding_bits(self):
        palette = bytes([10, 20, 30, 200, 210, 220])
        raw_rows = bytes([
            0, 0b101_00000,
            0, 0b010_00000,
        ])
        png = pngparser.PngParser(BytesIO(_make_png(3, 2, 1, 3, raw_rows, palette)))
        img = png.get_image_data()

        self.assertEqual(len(img.scanlines), 2)
        self.assertEqual(len(img.scanlines[0].data), 1)
        self.assertEqual(img._get_pixels(img.scanlines[0].data),
                         [(200, 210, 220), (10, 20, 30), (200, 210, 220)])
        self.assertEqual(img._get_pixels(img.scanlines[1].data),
                         [(10, 20, 30), (200, 210, 220), (10, 20, 30)])

        shown = self._capture_shown_image(img)
        self.assertEqual(shown['mode'], 'RGB')
        self.assertEqual(shown['size'], (4, 2))
        self.assertEqual(shown['pixels'][1:4],
                         [(200, 210, 220), (10, 20, 30), (200, 210, 220)])

    def test_pal2_scanlines_and_show(self):
        palette = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 0])
        raw_rows = bytes([
            0, 0b00_01_10_11, 0b01_000000,
            0, 0b11_10_01_00, 0b10_000000,
        ])
        png = pngparser.PngParser(BytesIO(_make_png(5, 2, 2, 3, raw_rows, palette)))
        img = png.get_image_data()

        self.assertEqual(len(img.scanlines), 2)
        self.assertEqual(len(img.scanlines[0].data), 2)
        self.assertEqual(img._get_pixels(img.scanlines[0].data),
                         [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (0, 255, 0)])
        self.assertEqual(img._get_pixels(img.scanlines[1].data),
                         [(255, 255, 0), (0, 0, 255), (0, 255, 0), (255, 0, 0), (0, 0, 255)])

        shown = self._capture_shown_image(img)
        self.assertEqual(shown['size'], (6, 2))
        self.assertEqual(shown['pixels'][1:6],
                         [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (0, 255, 0)])

    def test_pal4_ignores_out_of_range_padding_nibble(self):
        palette = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255])
        # Low nibble 0xf on both rows is unused padding past width=3.
        raw_rows = bytes([
            0, 0x01, 0x2f,
            0, 0x21, 0x0f,
        ])
        png = pngparser.PngParser(BytesIO(_make_png(3, 2, 4, 3, raw_rows, palette)))
        img = png.get_image_data()

        self.assertEqual(len(img.scanlines), 2)
        self.assertEqual(len(img.scanlines[0].data), 2)
        self.assertEqual(img._get_pixels(img.scanlines[0].data),
                         [(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        self.assertEqual(img._get_pixels(img.scanlines[1].data),
                         [(0, 0, 255), (0, 255, 0), (255, 0, 0)])

        shown = self._capture_shown_image(img)
        self.assertEqual(shown['size'], (4, 2))

    def test_grayscale_subbyte_and_16bit_scaling(self):
        cases = [
            (3, 1, 0, bytes([0, 0b101_00000]), [(255,), (0,), (255,)]),
            (5, 2, 0, bytes([0, 0b00_01_10_11, 0b10_000000]), [(0,), (85,), (170,), (255,), (170,)]),
            (3, 4, 0, bytes([0, 0x0f, 0x80]), [(0,), (255,), (136,)]),
            (2, 16, 0, bytes([0]) + struct.pack('>HH', 0x0000, 0xffff), [(0,), (255,)]),
        ]
        for width, bit_depth, color_type, raw_rows, expected in cases:
            with self.subTest(bit_depth=bit_depth):
                png = pngparser.PngParser(BytesIO(_make_png(width, 1, bit_depth, color_type, raw_rows)))
                img = png.get_image_data()
                self.assertEqual(len(img.scanlines), 1)
                self.assertEqual(img._get_pixels(img.scanlines[0].data), expected)

    def test_rgb48_scanlines_scaling_and_show(self):
        row = struct.pack('>HHHHHH', 0xffff, 0x0000, 0x8000, 0x0000, 0xffff, 0x4000)
        png = pngparser.PngParser(BytesIO(_make_png(2, 1, 16, 2, b'\x00' + row)))
        img = png.get_image_data()

        self.assertEqual(len(img.scanlines), 1)
        self.assertEqual(len(img.scanlines[0].data), 12)
        self.assertEqual(img._get_pixels(img.scanlines[0].data),
                         [(255, 0, 128), (0, 255, 64)])

        shown = self._capture_shown_image(img)
        self.assertEqual(shown['mode'], 'RGB')
        self.assertEqual(shown['size'], (3, 1))
        self.assertEqual(shown['pixels'], [(0, 0, 0), (255, 0, 128), (0, 255, 64)])

    def test_16bit_filter_unit_uses_full_pixel_byte_width(self):
        row0 = struct.pack('>HHHHHH', 0x1020, 0x3040, 0x5060, 0x1525, 0x3545, 0x5565)
        row1 = struct.pack('>HHHHHH', 0x0102, 0x0304, 0x0506, 0x2030, 0x4050, 0x6070)
        hdr = pngparser.PngParser(BytesIO(_make_png(2, 2, 16, 2, b'\x00' + row0 + b'\x00' + row1))).get_header()

        for filter_type in (1, 2, 3, 4):
            with self.subTest(filter_type=filter_type):
                filtered0 = apply_filter(hdr, filter_type, row0, None)
                filtered1 = apply_filter(hdr, filter_type, row1, row0)
                if filter_type == 1:
                    # First pixel is unchanged; second pixel subtracts the first pixel (6-byte stride).
                    expected_p2 = bytes((b - a) & 0xff for a, b in zip(row0[:6], row0[6:]))
                    self.assertEqual(bytes(filtered0), row0[:6] + expected_p2)
                raw = bytes([filter_type]) + bytes(filtered0) + bytes([filter_type]) + bytes(filtered1)
                png = pngparser.PngParser(BytesIO(_make_png(2, 2, 16, 2, raw)))
                img = png.get_image_data()
                self.assertEqual(bytes(img.scanlines[0].data), row0)
                self.assertEqual(bytes(img.scanlines[1].data), row1)
                self.assertEqual(bytes(undo_filter(hdr, filter_type, filtered0, None)), row0)
                self.assertEqual(bytes(img.to_bytes()), raw)

    def test_interlaced_pal4_and_rgb48_row_sizes(self):
        # 4x4 Adam7: pass1 (1px), pass4 (1px x 2rows -> y=0, y=4 => 1row), pass5 (2px x 1row), pass6 (2px x 2rows), pass7 (4px x 2rows)
        # pal4 (4 bpp): pass1=1B, pass4=1B, pass5=1B, pass6=1B*2, pass7=2B*2
        palette = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 0])
        pal4_raw = bytes([
            0, 0x00,         # pass 1 (1 px)
            0, 0x10,         # pass 4 (1 px)
            0, 0x23,         # pass 5 (2 px)
            0, 0x01, 0, 0x23,  # pass 6 (2 px x 2 rows)
            0, 0x01, 0x23, 0, 0x32, 0x10,  # pass 7 (4 px x 2 rows)
        ])
        png = pngparser.PngParser(BytesIO(_make_png(4, 4, 4, 3, pal4_raw, palette, interlace=1)))
        img = png.get_image_data()
        self.assertEqual([len(sc.data) for sc in img.scanlines], [1, 1, 1, 1, 1, 2, 2])

        # rgb48 (6 bytes/px): pass1=6B, pass4=6B, pass5=12B, pass6=12B*2, pass7=24B*2
        rgb48_raw = (
            b'\x00' + b'\x00' * 6
            + b'\x00' + b'\x00' * 6
            + b'\x00' + b'\x00' * 12
            + (b'\x00' + b'\x00' * 12) * 2
            + (b'\x00' + b'\x00' * 24) * 2
        )
        png48 = pngparser.PngParser(BytesIO(_make_png(4, 4, 16, 2, rgb48_raw, interlace=1)))
        img48 = png48.get_image_data()
        self.assertEqual([len(sc.data) for sc in img48.scanlines], [6, 6, 12, 12, 12, 24, 24])


if __name__ == '__main__':
    unittest.main()
