# -*- coding: utf-8 -*-
"""Generate the MahjongCopilot application icon.

Original stylised fan-art icon inspired by Tohka Yatogami (Date A Live):
long dark-violet hime-cut hair, amethyst eyes, golden spirit-armour shoulders
and a small golden flower hairpin.  Drawn entirely from vector shapes with
Pillow so the build is reproducible and no third-party artwork is bundled.

Usage: python tools/generate_toka_icon.py
Outputs: resources/icon.png (512), resources/icon.ico (multi-size),
         gui/web/icon.png (192).
"""
from __future__ import annotations

import math
import os
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
S = 4                       # supersampling factor
BASE = 512
W = BASE * S


def p(x, y):
    return (int(round(x * S)), int(round(y * S)))


def pts(points):
    return [p(x, y) for x, y in points]


def vgrad(stops):
    """Vertical RGB gradient from [(pos0..1, (r,g,b)), ...]."""
    rows = np.zeros((W, 3), dtype=np.float32)
    ys = np.linspace(0.0, 1.0, W)
    for i in range(len(stops) - 1):
        a, ca = stops[i]
        b, cb = stops[i + 1]
        m = (ys >= a) & (ys <= b)
        t = ((ys[m] - a) / max(1e-6, b - a))[:, None]
        rows[m] = np.array(ca, dtype=np.float32) * (1 - t) + np.array(cb, dtype=np.float32) * t
    arr = np.repeat(rows[:, None, :], W, axis=1).astype(np.uint8)
    return Image.fromarray(arr, "RGB")


def paste_shape(img, mask, grad):
    img.paste(grad, (0, 0), mask)


def poly_mask(points, smooth=False, samples=14):
    pts_ = catmull_closed(points, samples) if smooth else points
    m = Image.new("L", (W, W), 0)
    ImageDraw.Draw(m).polygon(pts(pts_), fill=255)
    return m


def catmull_closed(ctrl, samples=14):
    n = len(ctrl)
    out = []
    for i in range(n):
        p0, p1, p2, p3 = ctrl[(i - 1) % n], ctrl[i], ctrl[(i + 1) % n], ctrl[(i + 2) % n]
        for j in range(samples):
            t = j / samples
            t2, t3 = t * t, t * t * t
            x = 0.5 * ((2 * p1[0]) + (-p0[0] + p2[0]) * t +
                       (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2 +
                       (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
            y = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * t +
                       (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2 +
                       (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
            out.append((x, y))
    return out


def catmull_open(ctrl, samples=16):
    ext = [ctrl[0]] + list(ctrl) + [ctrl[-1]]
    out = []
    for i in range(1, len(ext) - 2):
        p0, p1, p2, p3 = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]
        for j in range(samples):
            t = j / samples
            t2, t3 = t * t, t * t * t
            x = 0.5 * ((2 * p1[0]) + (-p0[0] + p2[0]) * t +
                       (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2 +
                       (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
            y = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * t +
                       (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2 +
                       (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
            out.append((x, y))
    out.append(ctrl[-1])
    return out


def ellipse_mask(x0, y0, x1, y1):
    m = Image.new("L", (W, W), 0)
    ImageDraw.Draw(m).ellipse(pts([(x0, y0), (x1, y1)]), fill=255)
    return m


def curve_line(draw, points, fill, width, samples=16, closed=False):
    dense = catmull_closed(points, samples) if closed else catmull_open(points, samples)
    draw.line(pts(dense), fill=fill, width=max(1, int(round(width * S))), joint="curve")


def soft_overlay(img, draw_fn, blur=0):
    ov = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(ov))
    if blur:
        ov = ov.filter(ImageFilter.GaussianBlur(blur * S))
    return Image.alpha_composite(img, ov)


def change_saturation(img, factor):
    return img


def sparkle(draw, cx, cy, r, fill):
    """Four-point diamond star."""
    points = [(cx, cy - r), (cx + r * 0.24, cy - r * 0.24), (cx + r, cy),
              (cx + r * 0.24, cy + r * 0.24), (cx, cy + r),
              (cx - r * 0.24, cy + r * 0.24), (cx - r, cy),
              (cx - r * 0.24, cy - r * 0.24)]
    draw.polygon(pts(points), fill=fill)


def build_icon():
    # ------------------------------------------------------------------ bg
    bg = vgrad([(0.0, (18, 12, 40)), (0.48, (42, 22, 83)), (1.0, (25, 16, 52))]).convert("RGBA")
    # radial violet-pink aura behind the character
    yy, xx = np.mgrid[0:W, 0:W].astype(np.float32)
    nx = (xx - 256 * S) / (280 * S)
    ny = (yy - 238 * S) / (285 * S)
    dist = np.sqrt(nx * nx + ny * ny)
    aura = np.clip(1.0 - dist, 0, 1) ** 1.7
    arr = np.asarray(bg).astype(np.float32)
    glow_col = np.array([213, 108, 255], dtype=np.float32)
    pink_col = np.array([255, 110, 190], dtype=np.float32)
    arr[..., :3] = arr[..., :3] * (1 - 0.46 * aura[..., None]) + glow_col * (0.46 * aura[..., None])
    # warm lower-right accent
    nx2 = (xx - 410 * S) / (190 * S)
    ny2 = (yy - 380 * S) / (190 * S)
    warm = np.clip(1.0 - np.sqrt(nx2 * nx2 + ny2 * ny2), 0, 1) ** 2.0
    arr[..., :3] = arr[..., :3] * (1 - 0.24 * warm[..., None]) + pink_col * (0.24 * warm[..., None])
    bg = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGBA")

    # fine stars / bokeh in background
    def bg_fx(d):
        for (cx, cy, r, a, col) in [
            (68, 92, 7, 225, (255, 224, 150)), (440, 74, 6, 210, (255, 231, 178)),
            (86, 305, 4, 160, (255, 255, 255)), (430, 252, 5, 190, (255, 220, 245)),
            (402, 420, 3.5, 140, (255, 231, 178)), (54, 190, 3, 130, (213, 196, 255)),
        ]:
            sparkle(d, cx, cy, r, col + (a,))
        for (cx, cy, r) in [(118, 60, 2), (394, 105, 1.8), (464, 170, 2.2), (34, 380, 2.0),
                            (448, 330, 1.6), (72, 430, 1.4), (330, 42, 1.6)]:
            d.ellipse(pts([(cx - r, cy - r), (cx + r, cy + r)]), fill=(235, 220, 255, 170))
        # faint halo ring
        d.arc(pts([(60, 56), (452, 448)]), start=200, end=340, fill=(255, 255, 255, 26), width=int(2 * S))

    bg = soft_overlay(bg, bg_fx, blur=0)
    img = bg

    # ------------------------------------------------------------- back hair
    hair_grad_back = vgrad([(0.0, (52, 31, 102)), (0.45, (46, 27, 92)), (1.0, (31, 18, 68))])
    back_ctrl = [
        (256, 50), (197, 56), (139, 94), (103, 158), (80, 228), (64, 312), (46, 402),
        (30, 468), (54, 486), (76, 470), (96, 492), (118, 468), (140, 490), (164, 468),
        (188, 489), (220, 472), (256, 486), (292, 472), (324, 489), (348, 468), (372, 490),
        (394, 468), (416, 492), (438, 470), (458, 486), (482, 468), (466, 402), (448, 312),
        (432, 228), (409, 158), (373, 94), (315, 56),
    ]
    paste_shape(img, poly_mask(back_ctrl, smooth=True, samples=10), hair_grad_back)

    # outer flowing locks (slightly lighter)
    lock_grad_l = vgrad([(0.0, (64, 39, 124)), (0.58, (53, 31, 108)), (1.0, (58, 43, 135))])
    left_lock = [(150, 118), (108, 168), (78, 264), (58, 356), (36, 464), (62, 480),
                 (88, 430), (104, 350), (124, 268), (146, 198), (170, 144)]
    paste_shape(img, poly_mask(left_lock, smooth=True, samples=12), lock_grad_l)
    right_lock = [(362, 118), (404, 168), (434, 264), (454, 356), (476, 464), (450, 480),
                  (424, 430), (408, 350), (388, 268), (366, 198), (342, 144)]
    paste_shape(img, poly_mask(right_lock, smooth=True, samples=12), lock_grad_l)

    def back_highlights(d):
        # flowing violet sheen ribbons in the back hair
        curve_line(d, [(118, 190), (92, 270), (78, 348), (62, 438)], (196, 154, 255, 96), 7, samples=10)
        curve_line(d, [(104, 236), (86, 312), (72, 380)], (150, 204, 255, 70), 3.2, samples=10)
        curve_line(d, [(400, 184), (424, 268), (440, 350), (454, 438)], (196, 154, 255, 96), 7, samples=10)
        curve_line(d, [(416, 232), (434, 310), (448, 380)], (150, 204, 255, 64), 3.2, samples=10)
        curve_line(d, [(152, 198), (136, 268), (122, 348), (106, 430)], (125, 95, 220, 80), 5, samples=10)
        curve_line(d, [(360, 198), (376, 268), (392, 348), (406, 430)], (125, 95, 220, 80), 5, samples=10)
        # bottom tip blue-violet gradient accents
        for (x, y, w) in [(50, 456, 8), (446, 452, 8), (84, 470, 5), (414, 468, 5)]:
            d.ellipse(pts([(x - w, y - 15), (x + w, y + 15)]), fill=(110, 130, 255, 70))

    img = soft_overlay(img, back_highlights, blur=1.2)

    # ----------------------------------------------------------------- body
    # neck
    neck = [(231, 326), (281, 326), (287, 408), (256, 432), (225, 408)]
    paste_shape(img, poly_mask(neck, smooth=True, samples=8),
                vgrad([(0.0, (247, 205, 190)), (1.0, (229, 166, 155))]))

    # dark spirit dress shoulders
    dress = [(62, 512), (92, 462), (132, 430), (190, 404), (256, 424), (322, 404),
             (380, 430), (420, 462), (450, 512)]
    paste_shape(img, poly_mask(dress, smooth=True, samples=10),
                vgrad([(0.0, (45, 30, 82)), (1.0, (22, 14, 43))]))
    # inner violet collar panel
    chest = [(202, 414), (256, 436), (310, 414), (330, 512), (182, 512)]
    paste_shape(img, poly_mask(chest, smooth=False), vgrad([(0.0, (73, 43, 136)), (1.0, (32, 18, 64))]))

    def dress_fx(d):
        # gold trim along the neckline
        curve_line(d, [(190, 414), (222, 438), (256, 452), (290, 438), (322, 414)], (255, 214, 122, 255), 4.2, samples=12)
        curve_line(d, [(198, 427), (230, 450), (256, 463), (282, 450), (314, 427)], (158, 102, 38, 180), 1.8, samples=12)

    img = soft_overlay(img, dress_fx, blur=0)

    # golden pauldrons (Tohka's spirit armour)
    gold = vgrad([(0.0, (255, 236, 168)), (0.36, (246, 196, 86)), (0.75, (213, 144, 45)), (1.0, (156, 92, 24))])
    gold_dark = vgrad([(0.0, (183, 116, 31)), (1.0, (88, 48, 16))])
    left_pauldron = [(88, 512), (102, 476), (138, 440), (190, 414), (228, 430), (214, 458), (182, 478), (164, 512)]
    right_pauldron = [(424, 512), (410, 476), (374, 440), (322, 414), (284, 430), (298, 458), (330, 478), (348, 512)]
    # dark under-rim + main plate
    for shape in (left_pauldron, right_pauldron):
        under = [(x + (1 if x > 256 else -1) * 2.0, y + 4.0) for x, y in shape]
        paste_shape(img, poly_mask(under, smooth=True, samples=8), gold_dark)
    paste_shape(img, poly_mask(left_pauldron, smooth=True, samples=10), gold)
    paste_shape(img, poly_mask(right_pauldron, smooth=True, samples=10), gold)

    def armor_fx(d):
        curve_line(d, [(110, 486), (146, 452), (190, 430)], (255, 250, 220, 195), 4.0, samples=10)
        curve_line(d, [(404, 486), (368, 452), (324, 430)], (255, 250, 220, 195), 4.0, samples=10)
        curve_line(d, [(144, 492), (176, 464), (208, 448)], (128, 72, 22, 150), 2.4, samples=10)
        curve_line(d, [(370, 492), (338, 464), (306, 448)], (128, 72, 22, 150), 2.4, samples=10)
        d.ellipse(pts([(170, 453), (183, 466)]), fill=(255, 240, 186, 240))
        d.ellipse(pts([(331, 453), (344, 466)]), fill=(255, 240, 186, 240))

    img = soft_overlay(img, armor_fx, blur=0.4)

    # chest gem (magenta spirit core)
    gem = [(256, 446), (269, 461), (256, 481), (243, 461)]
    paste_shape(img, poly_mask(gem, smooth=False),
                vgrad([(0.0, (255, 122, 192)), (0.5, (238, 55, 142)), (1.0, (132, 25, 86))]))
    def gem_fx(d):
        d.polygon(pts([(256, 449), (261, 459), (252, 458)]), fill=(255, 232, 246, 220))
        d.line(pts([(243, 461), (269, 461)]), fill=(255, 179, 220, 150), width=int(1.2 * S))
    img = soft_overlay(img, gem_fx, blur=0.2)

    # ------------------------------------------------------------------ face
    face_ctrl = [(256, 146), (204, 151), (168, 184), (158, 228), (165, 276), (189, 316),
                 (226, 341), (256, 351), (286, 341), (323, 316), (347, 276), (354, 228),
                 (344, 184), (308, 151)]
    face_mask = poly_mask(face_ctrl, smooth=True, samples=16)
    paste_shape(img, face_mask, vgrad([(0.0, (255, 232, 222)), (0.55, (255, 225, 212)), (1.0, (247, 195, 180))]))

    # soft face shading: warm cheek blush + forehead shadow from fringe
    def face_soft(d):
        d.ellipse(pts([(160, 288), (210, 314)]), fill=(255, 112, 146, 92))
        d.ellipse(pts([(302, 288), (352, 314)]), fill=(255, 112, 146, 92))
        # cool shadow cast by bangs
        d.polygon(pts([(154, 184), (358, 184), (350, 214), (256, 226), (162, 214)]), fill=(92, 50, 122, 52))
        # warm nose tip glow
        d.ellipse(pts([(247, 286), (265, 300)]), fill=(255, 170, 155, 50))

    img = soft_overlay(img, face_soft, blur=5.5)

    # ------------------------------------------------------------------ eyes
    eye_col = (33, 18, 56)
    lash_dark = (27, 13, 44)

    def eye_points(side):
        # side: -1 = viewer's left eye, +1 = right eye
        def X(x):
            return x if side < 0 else 512 - x
        ctrl = [(163, 261), (176, 239), (194, 229), (213, 236), (226, 259),
                (216, 278), (197, 289), (177, 281)]
        return [(X(x), y) for x, y in ctrl]

    for side in (-1, 1):
        ctrl = eye_points(side)
        e_mask = poly_mask(ctrl, smooth=True, samples=16)
        # white sclera with lavender top shade
        paste_shape(img, e_mask, vgrad([(0.0, (231, 219, 244)), (0.38, (255, 251, 250)), (1.0, (255, 244, 240))]))
        cx = 194 if side < 0 else 318
        cy = 256
        # iris vertical gradient clipped to eye shape
        iris_mask = ellipse_mask(cx - 18.5, cy - 22, cx + 18.5, cy + 23)
        iris_mask = Image.composite(iris_mask, Image.new("L", (W, W), 0), e_mask)
        iris_grad = vgrad([(0.0, (44, 19, 88)), (0.30, (83, 39, 155)), (0.66, (132, 75, 226)),
                           (0.84, (188, 131, 255)), (1.0, (235, 202, 255))])
        paste_shape(img, iris_mask, iris_grad)

        def iris_fx(d, cx=cx, side=side):
            # radial dark limbal ring
            d.ellipse(pts([(cx - 18.5, cy - 22), (cx + 18.5, cy + 23)]), outline=(42, 18, 82, 230), width=int(2.1 * S))
            # pupil
            d.ellipse(pts([(cx - 7.0, cy - 11.5), (cx + 7.0, cy + 10.5)]), fill=(24, 10, 46, 245))
            # lower reflected glow crescent
            d.arc(pts([(cx - 14.5, cy - 17), (cx + 14.5, cy + 18)]), start=18, end=162,
                  fill=(246, 220, 255, 205), width=int(2.2 * S))
            # deep upper shade
            d.arc(pts([(cx - 15.5, cy - 20), (cx + 15.5, cy + 13)]), start=202, end=338,
                  fill=(43, 17, 89, 170), width=int(3.2 * S))
            # highlights (same upper-left relative to face)
            hx = cx - 7.2 if side < 0 else cx - 7.2
            d.ellipse(pts([(hx - 5.0, cy - 13.2), (hx + 5.0, cy - 3.2)]), fill=(255, 255, 255, 250))
            d.ellipse(pts([(cx + 6.5, cy + 7.5), (cx + 10.0, cy + 11.2)]), fill=(255, 238, 255, 220))
            d.ellipse(pts([(cx - 12.0, cy + 9.0), (cx - 9.5, cy + 11.5)]), fill=(255, 255, 255, 185))

        img = soft_overlay(img, iris_fx, blur=0.25)

        # eyelashes + outer flick
        def lash_fx(d, side=side, ctrl=ctrl):
            dense = catmull_open(ctrl[:5] + [ctrl[4]], samples=14) if False else None
            # upper lash follows first 5 control points through inner corner
            upper = catmull_open(ctrl[:5], samples=16)
            d.line(pts(upper), fill=lash_dark + (255,), width=int(6.0 * S), joint="curve")
            # outer upward lash flick
            ox = ctrl[0][0]
            oy = ctrl[0][1]
            direction = -1 if side < 0 else 1
            d.polygon(pts([(ox - direction * 1, oy + 2), (ox + direction * 9.5, oy - 10.5),
                           (ox + direction * 2.5, oy + 6.5), (ox + direction * 9.0, oy + 5.5)]), fill=lash_dark + (255,))
            # lower lash line, lighter and shorter
            lower = catmull_open(ctrl[4:8] + [ctrl[0]], samples=14)
            d.line(pts(lower), fill=(70, 42, 100, 180), width=int(2.0 * S), joint="curve")
            # small crease above eye
            crease = [(x, y - 6) for x, y in upper[4:-4]]
            d.line(pts(crease), fill=(155, 105, 128, 95), width=int(1.3 * S), joint="curve")

        img = soft_overlay(img, lash_fx, blur=0.3)

        # eyebrow (gentle confident arc)
        def brow_fx(d, side=side):
            if side < 0:
                ctrl_b = [(165, 215), (182, 207), (201, 204), (220, 210)]
            else:
                ctrl_b = [(347, 215), (330, 207), (311, 204), (292, 210)]
            curve_line(d, ctrl_b, (54, 32, 90, 215), 3.1, samples=14)

        img = soft_overlay(img, brow_fx, blur=0.35)

    # ------------------------------------------------------------------ nose
    def nose_fx(d):
        curve_line(d, [(255, 289), (257.5, 295), (254, 297)], (204, 131, 132, 190), 1.9, samples=10)
        d.ellipse(pts([(252, 289), (257, 291)]), fill=(255, 247, 240, 200))

    img = soft_overlay(img, nose_fx, blur=0.25)

    # ------------------------------------------------------------------ mouth
    mouth = [(240, 311), (248, 315), (256, 317), (264, 315), (272, 311),
             (268, 323), (259, 330), (256, 331), (253, 330), (244, 323)]
    paste_shape(img, poly_mask(mouth, smooth=True, samples=12), vgrad([(0.0, (104, 38, 68)), (1.0, (190, 70, 104))]))

    def mouth_fx(d):
        # tongue / inner glow
        d.ellipse(pts([(248, 321), (264, 331)]), fill=(255, 141, 158, 255))
        # top lip line
        curve_line(d, [(238, 310), (248, 315), (256, 317), (264, 315), (274, 309)], (109, 41, 74, 235), 2.5, samples=12)
        # lower lip soft highlight
        d.arc(pts([(250, 320), (262, 331)]), start=20, end=160, fill=(255, 190, 190, 180), width=int(1.8 * S))
        # tiny smile corner dimples
        d.ellipse(pts([(237.2, 309.0), (240.2, 312.0)]), fill=(140, 60, 85, 150))
        d.ellipse(pts([(271.8, 309.0), (274.8, 312.0)]), fill=(140, 60, 85, 150))

    img = soft_overlay(img, mouth_fx, blur=0.25)

    # ------------------------------------------------------------ front hair
    # long hime side locks framing the cheeks
    side_grad = vgrad([(0.0, (59, 36, 118)), (0.36, (55, 33, 111)), (0.76, (48, 29, 102)), (1.0, (62, 47, 142))])
    left_side = [(166, 122), (132, 152), (116, 218), (108, 300), (102, 388), (108, 454),
                 (132, 484), (141, 414), (143, 336), (148, 264), (157, 214), (180, 160)]
    right_side = [(346, 122), (380, 152), (396, 218), (404, 300), (410, 388), (404, 454),
                  (380, 484), (371, 414), (369, 336), (364, 264), (355, 214), (332, 160)]
    paste_shape(img, poly_mask(left_side, smooth=True, samples=12), side_grad)
    paste_shape(img, poly_mask(right_side, smooth=True, samples=12), side_grad)

    # crown + blunt hime bangs (flat-ish fringe with subtle strand tips)
    fringe_bottom = [
        (392, 180), (393, 205), (380, 214), (365, 207), (353, 218), (338, 207), (322, 220),
        (307, 208), (290, 220), (275, 208), (256, 220), (237, 208), (222, 220), (205, 208),
        (190, 220), (175, 207), (160, 218), (147, 207), (133, 214), (120, 203), (120, 180),
    ]
    crown = [(122, 184), (134, 132), (168, 88), (214, 62), (256, 55), (298, 62), (344, 88),
             (378, 132), (390, 184)] + fringe_bottom[1:-1]
    crown_grad = vgrad([(0.0, (72, 45, 143)), (0.35, (61, 37, 124)), (0.72, (50, 29, 104)), (1.0, (44, 25, 92))])
    paste_shape(img, poly_mask(crown, smooth=False), crown_grad)

    # front hair shading, highlights and strand definition
    def hair_fx(d):
        # soft shadow at hairline
        d.polygon(pts([(132, 188), (380, 188), (370, 208), (345, 204), (330, 214), (315, 204),
                       (295, 216), (278, 205), (256, 217), (234, 205), (218, 216), (200, 204),
                       (185, 214), (170, 204), (150, 210), (137, 198)]), fill=(30, 14, 62, 95))
        # halo sheen across the crown
        curve_line(d, [(143, 172), (158, 132), (195, 106), (256, 100), (318, 106), (354, 132), (369, 172)],
                   (186, 140, 255, 128), 10.0, samples=14)
        curve_line(d, [(156, 158), (175, 124), (208, 108)], (226, 195, 255, 155), 4.0, samples=12)
        curve_line(d, [(218, 92), (246, 84), (262, 87)], (226, 195, 255, 130), 3.0, samples=10)
        curve_line(d, [(310, 108), (337, 124), (351, 148)], (200, 163, 255, 115), 3.2, samples=10)
        # subtle strand separations
        for path, alpha in [
            ([(256, 58), (250, 112), (246, 168), (246, 207)], 120),
            ([(224, 68), (211, 122), (204, 170), (203, 209)], 95),
            ([(288, 68), (301, 122), (308, 170), (309, 209)], 95),
            ([(180, 88), (165, 140), (158, 190), (162, 208)], 80),
            ([(332, 88), (347, 140), (354, 190), (350, 208)], 80),
        ]:
            curve_line(d, path, (27, 13, 58, alpha), 2.6, samples=14)
        # locks' vertical shine
        curve_line(d, [(126, 190), (121, 280), (117, 370), (120, 452)], (168, 120, 255, 92), 5.5, samples=14)
        curve_line(d, [(127, 195), (124, 265), (122, 320)], (226, 195, 255, 96), 2.0, samples=12)
        curve_line(d, [(386, 190), (391, 280), (395, 370), (392, 452)], (168, 120, 255, 92), 5.5, samples=14)
        curve_line(d, [(385, 195), (388, 265), (390, 320)], (226, 195, 255, 96), 2.0, samples=12)
        # blue-violet tips glow
        for box in [(104, 436, 140, 484), (372, 436, 408, 484)]:
            d.ellipse(pts([(box[0], box[1]), (box[2], box[3])]), fill=(104, 112, 255, 62))

    img = soft_overlay(img, hair_fx, blur=0.85)

    # --------------------------------------------------------------- hairpin
    # golden six-petal flower clip on the right temple, with magenta core
    fx_cx, fx_cy = 371, 158
    def flower(d):
        for i in range(6):
            ang = math.radians(i * 60 - 90)
            px = fx_cx + math.cos(ang) * 12.0
            py = fx_cy + math.sin(ang) * 12.0
            # petal as rotated ellipse polygon
            pts_ = []
            for t in range(24):
                a = 2 * math.pi * t / 24
                ex = math.cos(a) * 7.0
                ey = math.sin(a) * 4.6
                rx = ex * math.cos(ang) - ey * math.sin(ang)
                ry = ex * math.sin(ang) + ey * math.cos(ang)
                pts_.append((px + rx, py + ry))
            d.polygon(pts(pts_), fill=(255, 218, 112, 255))
            inner = []
            for t in range(20):
                a = 2 * math.pi * t / 20
                ex = math.cos(a) * 4.2
                ey = math.sin(a) * 2.2
                rx = ex * math.cos(ang) - ey * math.sin(ang)
                ry = ex * math.sin(ang) + ey * math.cos(ang)
                inner.append((px + rx - 1.2, py + ry - 1.2))
            d.polygon(pts(inner), fill=(255, 244, 190, 230))
        d.ellipse(pts([(fx_cx - 5.5, fx_cy - 5.5), (fx_cx + 5.5, fx_cy + 5.5)]), fill=(255, 83, 167, 255))
        d.ellipse(pts([(fx_cx - 2.6, fx_cy - 3.0), (fx_cx + 0.2, fx_cy - 0.2)]), fill=(255, 230, 245, 235))

    img = soft_overlay(img, flower, blur=0.15)

    # tiny sparkle accents around hair
    def sparkles(d):
        sparkle(d, 92, 138, 6.5, (255, 238, 170, 235))
        sparkle(d, 426, 190, 5.0, (255, 215, 246, 220))
        sparkle(d, 70, 360, 4.0, (215, 205, 255, 185))

    img = soft_overlay(img, sparkles, blur=0.15)

    # ------------------------------------------------------------- final mask
    # rounded-square alpha mask (squircle-like large radius)
    rounded = Image.new("L", (W, W), 0)
    ImageDraw.Draw(rounded).rounded_rectangle([0, 0, W - 1, W - 1], radius=108 * S, fill=255)
    img.putalpha(rounded)

    # downscale with LANCZOS for crisp anti-aliased edges
    final512 = img.resize((512, 512), Image.LANCZOS)
    return final512


def main():
    out = build_icon()
    res = ROOT / "resources"
    web = ROOT / "gui" / "web"
    (res / "icon.png").write_bytes(b"")
    out.save(res / "icon.png", optimize=True)
    ico_sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    out.save(res / "icon.ico", format="ICO", sizes=ico_sizes)
    out.save(web / "icon.png", optimize=True)
    web_icon = out.resize((192, 192), Image.LANCZOS)
    web_icon.save(web / "icon-192.png", optimize=True)
    print("Wrote", res / "icon.png", out.size)
    print("Wrote", res / "icon.ico", ico_sizes)
    print("Wrote", web / "icon.png", out.size)
    print("Wrote", web / "icon-192.png", web_icon.size)


if __name__ == "__main__":
    main()
