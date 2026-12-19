#!/usr/bin/env python3
"""Draw the Dourmouse app icon (1024x1024, opaque, no rounded corners: iOS rounds it). Needs Pillow."""
import sys
from PIL import Image, ImageDraw

S = 1024
SS = 3  # supersample for smooth edges
out = sys.argv[1] if len(sys.argv) > 1 else "icon-1024.png"

big = S * SS
img = Image.new("RGB", (big, big))
px = img.load()
top, bot = (22, 26, 44), (62, 74, 120)
for y in range(big):
    t = y / (big - 1)
    c = tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3))
    for x in range(big):
        px[x, y] = c

d = ImageDraw.Draw(img)
k = SS
def circle(cx, cy, r, fill):
    d.ellipse([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k], fill=fill)

white, pink, ink = (246, 248, 252), (255, 160, 184), (22, 26, 44)
# ears
circle(330, 360, 150, white); circle(330, 360, 92, pink)
circle(694, 360, 150, white); circle(694, 360, 92, pink)
# head
circle(512, 580, 290, white)
# eyes
circle(420, 560, 30, ink); circle(604, 560, 30, ink)
# nose
circle(512, 680, 34, pink)

img = img.resize((S, S), Image.LANCZOS)
img.save(out, "PNG")
