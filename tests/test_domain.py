import unittest

from flocklab.coords import (
    analyze_feasibility,
    map_press,
    target_map,
    transform_template,
)


class CoordinateTests(unittest.TestCase):
    def test_rotate_horizontal_domino_r90(self):
        template = {"width": 2, "height": 1, "cells": [[0, 0], [1, 0]]}
        cells, rw, rh = transform_template(template, 90)
        self.assertEqual((rw, rh), (1, 2))
        self.assertEqual(set(cells), {(0, 0), (0, 1)})

    def test_back_face_mirrors_into_unified_frame(self):
        template = {"width": 2, "height": 1, "cells": [[0, 0], [1, 0]]}
        mapped = map_press(
            template, orientation=0, face="back", origin_x=3, origin_y=1,
            cloth_width=5, cloth_height=5,
        )
        self.assertEqual({(m["x"], m["y"]) for m in mapped}, {(1, 1), (0, 1)})

    def test_blank_cells_have_upper_zero(self):
        target = target_map([{"x": 1, "y": 1, "min": 2, "max": 3}], 3, 2)
        self.assertEqual(target[(0, 0)], (0, 0))
        self.assertEqual(target[(1, 1)], (2, 3))
        self.assertEqual(target[(2, 1)], (0, 0))

    def test_tiny_cloth_cannot_use_vertical_triomino(self):
        target = target_map([
            {"x": 0, "y": 1, "min": 1, "max": 2},
            {"x": 2, "y": 1, "min": 1, "max": 2},
        ], 3, 2)
        cap = {
            "device_id": "DEV-B",
            "template": {"template_id": "T-H3", "width": 3, "height": 1,
                         "cells": [[0, 0], [1, 0], [2, 0]]},
            "thickness": 1,
            "orientations": [90],
        }
        result = analyze_feasibility(
            width=3, height=2, target=target, actual={},
            capabilities=[cap], remaining_layers=2, allow_mirror=True,
        )
        self.assertFalse(result["continuable"])
        locations = {(b["x"], b["y"]) for b in result["blockers"]}
        self.assertIn((0, 1), locations)
        self.assertIn((2, 1), locations)
        self.assertTrue(any("占位 1x3" in reason for b in result["blockers"] for reason in b["reasons"]))

    def test_l_scale_has_two_press_plan(self):
        cells = [
            {"x": 0, "y": 1, "min": 1, "max": 2},
            {"x": 1, "y": 1, "min": 2, "max": 3},
            {"x": 2, "y": 1, "min": 2, "max": 3},
            {"x": 3, "y": 1, "min": 3, "max": 3},
            {"x": 4, "y": 1, "min": 2, "max": 3},
            {"x": 4, "y": 2, "min": 2, "max": 3},
            {"x": 4, "y": 3, "min": 2, "max": 3},
            {"x": 4, "y": 4, "min": 2, "max": 3},
        ]
        target = target_map(cells, 5, 5)
        actual = {(0, 1): 1, (1, 1): 2, (2, 1): 2, (3, 1): 3, (4, 1): 2}
        cap = {
            "device_id": "DEV-B",
            "template": {"template_id": "T-H3", "width": 3, "height": 1,
                         "cells": [[0, 0], [1, 0], [2, 0]]},
            "thickness": 1,
            "orientations": [90],
        }
        result = analyze_feasibility(
            width=5, height=5, target=target, actual=actual,
            capabilities=[cap], remaining_layers=2, allow_mirror=False,
        )
        self.assertTrue(result["continuable"], result["blockers"])
        self.assertEqual(result["plan"]["press_count"], 2)
        self.assertEqual(
            {frozenset((c["x"], c["y"]) for c in press["cells"])
             for press in result["plan"]["presses"]},
            {frozenset({(4, 2), (4, 3), (4, 4)})},
        )


if __name__ == "__main__":
    unittest.main()
