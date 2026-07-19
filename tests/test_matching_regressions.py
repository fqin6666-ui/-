import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

import batch_order_cards as batch


class MatchingRegressionTests(unittest.TestCase):
    def test_generated_jsx_preserves_names_inside_row_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, jsx_path, _ = batch.write_photoshop_scripts([], Path(tmp))
            jsx = Path(jsx_path).read_text(encoding="utf-8")

            self.assertIn('group.name = generatedLayerName(item.row, side, "GROUP")', jsx)
            self.assertNotIn('layer.name = generatedLayerName(item.row, side, "TEXT_"', jsx)
            self.assertNotIn('side.toUpperCase() + "_ORDER_IMAGE"', jsx)
            self.assertNotIn('bg.name = generatedLayerName(item.row, side, "BG")', jsx)
            self.assertNotIn('layer.name = String(layer.name || "TEXT")', jsx)

    def test_compact_text_headers_do_not_shift_formula_into_content(self):
        headers = {
            "预览图片1": 13,
            "内容1": 14,
            "字体1": 15,
            "颜色1": 16,
            "内容2": 17,
            "字体2": 18,
            "颜色2": 19,
        }
        values = {
            13: '=DISPIMG("preview",1)',
            14: "Real content",
            15: "Rock Salt",
            16: "Black (#000000)",
            17: "Second content",
            18: "Arial",
            19: "Red (#DD0000)",
        }

        first = batch.block_from_headers(values, headers, 1)
        second = batch.block_from_headers(values, headers, 2)

        self.assertEqual(first["content"], "Real content")
        self.assertEqual(first["font"], "Rock Salt")
        self.assertEqual(first["color"], "Black (#000000)")
        self.assertEqual(first["icon"], "")
        self.assertEqual(first["remark"], "")
        self.assertEqual(second["content"], "Second content")
        self.assertEqual(second["font"], "Arial")
        self.assertEqual(second["color"], "Red (#DD0000)")

    def test_rejects_implausible_detected_card_rect(self):
        ok, _ = batch.card_rect_is_plausible((122, 20, 380, 178), (400, 400), (0, 200))
        self.assertTrue(ok)

        ok, reason = batch.card_rect_is_plausible((120, 25, 297, 180), (400, 400), (0, 200))
        self.assertFalse(ok)
        self.assertIn(reason, {"aspect-ratio", "width-ratio"})

    def test_assigns_order_images_by_content_when_suffixes_are_reversed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            front_crop = self._solid(root / "front.png", "blue")
            back_crop = self._solid(root / "back.png", "red")
            suffix_front = self._solid(root / "ORDER_1.jpg", "red")
            suffix_back = self._solid(root / "ORDER_2.jpg", "blue")
            crops = self._crops(front_crop, back_crop)
            candidates = [
                {"path": str(suffix_front), "name": suffix_front.name},
                {"path": str(suffix_back), "name": suffix_back.name},
            ]

            matches, report = batch.assign_order_candidates_by_content(candidates, crops)

            self.assertEqual(Path(matches["front"]["path"]).name, "ORDER_2.jpg")
            self.assertEqual(Path(matches["back"]["path"]).name, "ORDER_1.jpg")
            self.assertTrue(report["contentOverride"])

    def test_exif_orientation_is_applied_before_order_side_assignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = Image.new("RGB", (120, 80), "white")
            draw = ImageDraw.Draw(source)
            draw.rectangle((0, 0, 35, 79), fill="red")
            draw.rectangle((36, 0, 119, 30), fill="blue")
            candidate = root / "ORDER_1.jpg"
            exif = source.getexif()
            exif[274] = 6
            source.save(candidate, quality=100, exif=exif)
            source.close()

            back = root / "back.png"
            with Image.open(candidate) as raw:
                with ImageOps.exif_transpose(raw).convert("RGB") as oriented:
                    oriented.save(back)
            front = self._solid(root / "front.png", "green", size=(80, 120))
            crops = self._crops(front, back)

            matches, report = batch.assign_order_candidates_by_content(
                [{"path": str(candidate), "name": candidate.name}],
                crops,
            )

            self.assertIsNone(matches["front"])
            self.assertEqual(Path(matches["back"]["path"]).name, candidate.name)
            self.assertLess(report["scored"][0]["backScore"], report["scored"][0]["frontScore"])

    def test_full_card_overlay_is_not_reduced_to_small_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = Image.new("RGB", (260, 160), "white")
            draw = ImageDraw.Draw(source)
            draw.rectangle((5, 5, 254, 154), outline="black", width=4)
            draw.rectangle((20, 25, 100, 135), fill="navy")
            draw.ellipse((145, 30, 235, 120), fill="gold")
            source_path = root / "source.jpg"
            preview_path = root / "preview.jpg"
            source.save(source_path, quality=100)
            source.save(preview_path, quality=100)
            source.close()

            result = batch.estimate_order_overlay(source_path, preview_path)

            self.assertTrue(result["accepted"])
            self.assertGreater(result["area"], 0.75)
            self.assertTrue(result["fullCoverage"])

    def test_recognizes_consecutive_numbered_template_pair(self):
        self.assertTrue(batch.candidate_paths_form_pair("6-(5) 拷贝.png", "6-(6) 拷贝.png"))
        self.assertTrue(batch.candidate_paths_form_pair("5 (1).jpg", "5 (2).jpg"))
        self.assertTrue(batch.candidate_paths_form_pair("51 拷贝.png", "52 拷贝.png"))
        self.assertFalse(batch.candidate_paths_form_pair("51 拷贝.png", "53 拷贝.png"))
        self.assertTrue(batch.candidate_paths_form_pair("a1.png", "a2.png"))
        self.assertTrue(batch.candidate_paths_form_pair("名片1 拷贝.png", "名片2 拷贝.png"))
        self.assertFalse(batch.candidate_paths_form_pair("a1.png", "b2.png"))
        self.assertTrue(batch.candidate_paths_form_pair("2 (7-1).jpg", "2 (8-1).jpg"))
        self.assertFalse(batch.candidate_paths_form_pair("2 (7-1).jpg", "2 (8-2).jpg"))
        self.assertTrue(batch.candidate_paths_form_pair("2 (1)用cmyk.jpg", "2 (2)用cmyk.jpg"))
        self.assertTrue(batch.candidate_paths_form_pair("1 (2-1)用cmyk 拷贝.png", "1 (3-1)用cmyk 拷贝.png"))
        self.assertTrue(batch.candidate_paths_form_pair("3-（18） (1) 拷贝.png", "3-（18） (2) 拷贝.png"))
        self.assertFalse(batch.candidate_paths_form_pair("3 (5).jpg", "3 (13).jpg"))
        self.assertTrue(batch.candidate_paths_form_pair("2.png", "2-1.png"))
        self.assertTrue(batch.candidate_paths_form_pair("1 copy.png", "1(1) copy.png"))
        self.assertTrue(batch.candidate_paths_form_pair("aa11.png", "aa22.png"))
        self.assertTrue(batch.candidate_paths_form_pair("1 (11) copy.png", "1 (12) copy.png"))
        self.assertFalse(batch.candidate_paths_form_pair("1 (10) copy.png", "1 (11) copy.png"))

    def test_high_confidence_uncovered_side_supplies_mate_for_covered_side(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            row_dir = root / "row016"
            row_dir.mkdir()
            wrong = self._solid(root / "wrong.png", "red")
            mate = self._solid(root / "1 (12) copy.png", "blue")
            anchor = self._solid(root / "1 (11) copy.png", "green")
            front_crop = self._solid(root / "front.png", "blue")
            back_crop = self._solid(root / "back.png", "green")
            item = {
                "bestFront": {"path": str(wrong), "name": wrong.name, "frontScore": 0.28},
                "bestBack": {"path": str(anchor), "name": anchor.name, "backScore": 0.03},
                "orderFront": {"placement": {"fullCoverage": True}},
                "backImage": str(anchor),
                "frontImage": str(wrong),
                "matchReview": {},
            }

            result = batch.apply_high_confidence_pair_anchor(
                item, self._crops(front_crop, back_crop), row_dir
            )

            self.assertEqual(Path(result["bestFront"]["path"]), mate)
            self.assertEqual(result["bestFront"]["selectionMode"], "high-confidence-mate")
            self.assertEqual(result["matchReview"]["pairAnchor"]["side"], "back")

    def test_base_file_is_preferred_as_mate_for_dash_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = self._solid(root / "2.png", "blue")
            dash_one = self._solid(root / "2-1.png", "green")
            self._solid(root / "2-2.png", "red")

            self.assertEqual(batch.definite_pair_mate(dash_one), base)

    def test_prefers_plain_numeric_pair_when_independent_gain_is_tiny(self):
        ranked = [
            {"path": "2 (6) 拷贝.png", "frontScore": 0.103182, "backScore": 0.086590},
            {"path": "51 拷贝.png", "frontScore": 0.108345, "backScore": 0.049470},
            {"path": "52 拷贝.png", "frontScore": 0.108345, "backScore": 0.049470},
        ]

        front, back, mode = batch.choose_best_side_candidates(ranked)

        self.assertEqual({Path(front["path"]).name, Path(back["path"]).name}, {"51 拷贝.png", "52 拷贝.png"})
        self.assertEqual(mode, "consecutive-number-pair")

    def test_pair_preference_cannot_override_clearly_better_independent_match(self):
        ranked = [
            {"path": "aq1 (2).png", "frontScore": 0.1400, "backScore": 0.30},
            {"path": "aq2.png", "frontScore": 0.30, "backScore": 0.1448},
            {"path": "4-(1) 拷贝.png", "frontScore": 0.1456, "backScore": 0.30},
            {"path": "4-(2) 拷贝.png", "frontScore": 0.30, "backScore": 0.1561},
        ]

        front, back, mode = batch.choose_best_side_candidates(ranked)

        self.assertEqual(front["path"], "aq1 (2).png")
        self.assertEqual(back["path"], "aq2.png")
        self.assertEqual(mode, "independent")

    def test_neutral_backing_uses_preview_edge_color(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "preview.png"
            image = Image.new("RGB", (160, 100), (242, 244, 246))
            ImageDraw.Draw(image).rectangle((40, 20, 120, 80), fill=(20, 30, 40))
            image.save(path)
            image.close()

            color = batch.preview_edge_color(path)

            self.assertTrue(all(abs(actual - expected) <= 2 for actual, expected in zip(color, (242, 244, 246))))

    @staticmethod
    def _solid(path, color, size=(160, 100)):
        Image.new("RGB", size, color).save(path)
        return path

    @staticmethod
    def _crops(front_path, back_path):
        result = {}
        for side, path in (("front", front_path), ("back", back_path)):
            image = batch.matcher.open_rgb(path)
            try:
                result[side] = {
                    "path": str(path),
                    "vector": batch.matcher.image_vector_from_image(image),
                }
            finally:
                image.close()
        return result


if __name__ == "__main__":
    unittest.main()
