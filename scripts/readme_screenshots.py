"""README에 싣는 앱 화면을 데모 라이브러리로 다시 찍는다.

    xvfb-run -a -s "-screen 0 2400x1600x24" env QT_SCALE_FACTOR=2 \
        python scripts/linux_offscreen_check.py scripts/readme_screenshots.py

그림으로 그린 장면을 ffmpeg로 실제 영상 파일(정지 그림·무음)로 만들고, 실제 ffmpeg 어댑터와 실제 mpv로 앱을 띄운다.
받아쓰기·번역만 미리 적어 둔 대사를 돌려주는 가짜 어댑터다. 영상·제목·대사는 모두 이 파일에서 지어낸 것이라
남의 저작물이 들어가지 않는다. 데이터는 임시 폴더에 만들고 지운다. 결과는 `docs/assets/readme/`에 덮어쓴다.
화면을 그대로 잡으므로 앱 창이 다른 창에 가리지 않아야 한다.

README의 그림은 위 명령으로 Linux 클라우드 세션에서 찍었다(화면 배율 2, 창 1100×720 → 2200×1440). `libmpv2`, `xvfb`,
Qt xcb 라이브러리(`libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-shape0 libxcb-xkb1 libxkbcommon-x11-0`)가
있어야 한다. Windows에서는 `python scripts/readme_screenshots.py`로 실제 창을 띄우게 짰지만 돌려 보지는 않았다.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('--output', type=Path, default=ROOT / 'docs/assets/readme')
parser.add_argument('--demo', type=Path, help='데모 영상을 둘 폴더. 이미 만든 영상은 다시 쓰고 끝나도 지우지 않는다')
args = parser.parse_args()
if sys.platform != 'win32':
    # 표시 표면이 없는 Linux에서는 Chromium을 소프트웨어로 그린다.
    os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS', '') + ' --disable-gpu'

from PySide6.QtCore import QEventLoop, QPoint, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from my_video_manager.web_thumbnail import register_thumbnail_scheme
register_thumbnail_scheme()
from my_video_manager.adapters import FFmpegMediaReader
from my_video_manager.core import AppCore, Command, CommandType
from my_video_manager.subtitles import TranscriberCancelled, TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine
from my_video_manager.ui import MainWindow

W, H = 1280, 720


# ── 장면 그림 ─────────────────────────────────────────────────────────────────────────────────────────────

def _sky(p, *stops):
    gradient = QLinearGradient(0, 0, 0, H)
    for index, color in enumerate(stops):
        gradient.setColorAt(index / (len(stops) - 1), QColor(color))
    p.fillRect(0, 0, W, H, gradient)


def _stars(p, rng, count, bottom=H):
    p.setPen(Qt.PenStyle.NoPen)
    for _ in range(count):
        size = rng.choice((1, 1, 1.4, 2, 2.6))
        p.setBrush(QColor(255, 255, 255, rng.randint(70, 230)))
        p.drawEllipse(QPointF(rng.uniform(0, W), rng.uniform(0, bottom)), size, size)


def _glow(p, x, y, radius, color, alpha=150):
    gradient = QRadialGradient(x, y, radius)
    inner, outer = QColor(color), QColor(color)
    inner.setAlpha(alpha)
    outer.setAlpha(0)
    gradient.setColorAt(0, inner)
    gradient.setColorAt(1, outer)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(gradient)
    p.drawEllipse(QPointF(x, y), radius, radius)


def _disc(p, x, y, radius, color):
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(QPointF(x, y), radius, radius)


def _ridge(p, rng, base, height, color, *, rough=1.0, step=16):
    """여러 사인 파를 겹친 능선. rough가 크면 뾰족한 산, 작으면 완만한 언덕이다."""
    waves = [(rng.uniform(0.002, 0.006) * rough, rng.uniform(0, 6.28), 1.0),
             (rng.uniform(0.008, 0.016) * rough, rng.uniform(0, 6.28), 0.45),
             (rng.uniform(0.03, 0.05) * rough, rng.uniform(0, 6.28), 0.12 * rough)]
    path = QPainterPath(QPointF(0, H))
    for x in range(0, W + step, step):
        level = sum(math.sin(x * frequency + phase) * weight for frequency, phase, weight in waves)
        path.lineTo(x, base - (level + 1.6) / 3.2 * height)
    path.lineTo(W, H)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    p.drawPath(path)


def mountain(p, rng, palette):
    sky, sun, ridges = palette
    _sky(p, *sky)
    x, y = rng.uniform(W * 0.25, W * 0.75), rng.uniform(H * 0.3, H * 0.48)
    _glow(p, x, y, 330, sun, 120)
    _disc(p, x, y, 54, sun)
    for index, color in enumerate(ridges):
        _ridge(p, rng, H * (0.56 + index * 0.13), H * (0.34 - index * 0.04), color, rough=1.5 - index * 0.2)


def ocean(p, rng, palette):
    sky, sun, sea = palette
    horizon = H * 0.56
    _sky(p, *sky)
    x = rng.uniform(W * 0.3, W * 0.7)
    _glow(p, x, horizon - 30, 380, sun, 140)
    _disc(p, x, horizon - 34, 62, sun)
    gradient = QLinearGradient(0, horizon, 0, H)
    gradient.setColorAt(0, QColor(sea[0]))
    gradient.setColorAt(1, QColor(sea[1]))
    p.fillRect(QRectF(0, horizon, W, H - horizon), gradient)
    light = QColor(sun)
    for row in range(26):
        y = horizon + 8 + row ** 1.55 * 2.1
        spread = 40 + row * 15
        light.setAlpha(max(20, 170 - row * 6))
        pen = QPen(light, 2 + row * 0.22)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        for _ in range(3):
            start = x + rng.uniform(-spread, spread)
            p.drawLine(QPointF(start, y), QPointF(start + rng.uniform(18, 70 + row * 4), y))
    _ridge(p, rng, horizon + 6, 46, sea[2], rough=0.7)


def space(p, rng, palette):
    sky, planet, haze = palette
    _sky(p, *sky)
    for _ in range(3):
        _glow(p, rng.uniform(0, W), rng.uniform(0, H), rng.uniform(260, 460), haze, 60)
    _stars(p, rng, 260)
    x, y, radius = rng.uniform(W * 0.55, W * 0.8), rng.uniform(H * 0.4, H * 0.62), rng.uniform(150, 210)
    _glow(p, x, y, radius * 1.7, planet, 70)
    gradient = QRadialGradient(x - radius * 0.45, y - radius * 0.45, radius * 1.7)
    gradient.setColorAt(0, QColor(planet).lighter(135))
    gradient.setColorAt(0.55, QColor(planet))
    gradient.setColorAt(1, QColor('#05060d'))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(gradient)
    p.drawEllipse(QPointF(x, y), radius, radius)
    ring = QColor(planet).lighter(160)
    ring.setAlpha(150)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.save()
    p.translate(x, y)
    p.rotate(-18)
    for scale, width in ((1.75, 9), (2.0, 4)):
        p.setPen(QPen(ring, width))
        p.drawArc(QRectF(-radius * scale, -radius * 0.34, radius * scale * 2, radius * 0.68), 180 * 16, 180 * 16)
    p.restore()
    _disc(p, rng.uniform(W * 0.12, W * 0.3), rng.uniform(H * 0.2, H * 0.4), 26, QColor(planet).lighter(170))


def city(p, rng, palette):
    sky, moon, towers = palette
    _sky(p, *sky)
    _stars(p, rng, 90, H * 0.5)
    x, y = rng.uniform(W * 0.6, W * 0.85), H * 0.24
    _glow(p, x, y, 210, moon, 90)
    _disc(p, x, y, 44, moon)
    for layer, color in enumerate(towers):
        cursor = -20
        while cursor < W:
            width = rng.randint(54, 130)
            height = rng.randint(120, 330) * (0.75 + layer * 0.3)
            top = H - height - (60 - layer * 60)
            p.fillRect(QRectF(cursor, top, width, H - top), QColor(color))
            if layer:
                for wx in range(int(cursor) + 10, int(cursor + width) - 12, 18):
                    for wy in range(int(top) + 14, H, 24):
                        if rng.random() < 0.42:
                            p.fillRect(wx, wy, 9, 12, QColor(moon if rng.random() < 0.8 else '#7dd3fc'))
            cursor += width + rng.randint(4, 22)


def aurora(p, rng, palette):
    sky, lights, ridges = palette
    _sky(p, *sky)
    _stars(p, rng, 220, H * 0.7)
    for band, color in enumerate(lights):
        phase, frequency = rng.uniform(0, 6.28), rng.uniform(0.004, 0.007)
        for x in range(0, W, 6):
            top = H * (0.16 + band * 0.07) + math.sin(x * frequency + phase) * 60 + math.sin(x * 0.021 + phase) * 16
            height = 190 + math.sin(x * 0.013 + phase * 2) * 70
            gradient = QLinearGradient(0, top, 0, top + height)
            start = QColor(color)
            start.setAlpha(int(110 + 60 * math.sin(x * 0.05 + phase)))
            end = QColor(color)
            end.setAlpha(0)
            gradient.setColorAt(0, end)
            gradient.setColorAt(0.25, start)
            gradient.setColorAt(1, end)
            p.fillRect(QRectF(x, top, 6, height), gradient)
    for index, color in enumerate(ridges):
        _ridge(p, rng, H * (0.74 + index * 0.1), H * 0.22, color, rough=1.6)


def desert(p, rng, palette):
    sky, sun, dunes = palette
    _sky(p, *sky)
    x, y = rng.uniform(W * 0.2, W * 0.8), H * 0.3
    _glow(p, x, y, 300, sun, 130)
    _disc(p, x, y, 46, sun)
    for index, color in enumerate(dunes):
        _ridge(p, rng, H * (0.6 + index * 0.13), H * 0.2, color, rough=0.45)


def stage(p, rng, palette):
    back, beams, floor = palette
    _sky(p, *back)
    for index, color in enumerate(beams):
        origin = QPointF(W * (0.14 + index * 0.24) + rng.uniform(-30, 30), -40)
        target = W * (0.3 + index * 0.14) + rng.uniform(-60, 60)
        path = QPainterPath(origin)
        path.lineTo(target - 150, H * 0.82)
        path.lineTo(target + 150, H * 0.82)
        path.closeSubpath()
        gradient = QLinearGradient(origin, QPointF(target, H * 0.82))
        start, end = QColor(color), QColor(color)
        start.setAlpha(150)
        end.setAlpha(18)
        gradient.setColorAt(0, start)
        gradient.setColorAt(1, end)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(gradient)
        p.drawPath(path)
        _glow(p, target, H * 0.82, 190, color, 80)
    p.fillRect(QRectF(0, H * 0.8, W, H * 0.2), QColor(floor))
    p.setBrush(QColor('#07070b'))
    for x in range(-10, W + 40, 62):
        y = H * 0.93 + rng.uniform(-16, 14)
        p.drawEllipse(QPointF(x + rng.uniform(-8, 8), y), 27, 31)
        p.drawRoundedRect(QRectF(x - 40, y + 22, 80, 120), 30, 30)


def slide(p, rng, palette, heading='', points=()):
    """강의 화면: 왼쪽에 제목과 요점, 오른쪽에 막대 차트."""
    back, accent, ink = palette
    _sky(p, *back)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(accent))
    p.drawRoundedRect(QRectF(90, 96, 12, 62), 6, 6)
    p.setPen(QColor(ink))
    p.setFont(_font(52, bold=True))
    p.drawText(QRectF(126, 86, 800, 84), Qt.AlignmentFlag.AlignVCenter, heading)
    p.setFont(_font(30))
    for index, text in enumerate(points):
        y = 236 + index * 78
        _disc(p, 108, y + 22, 7, accent)
        p.setPen(QColor(ink))
        p.drawText(QRectF(138, y, 560, 46), Qt.AlignmentFlag.AlignVCenter, text)
    panel = QRectF(760, 220, 430, 380)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(255, 255, 255, 14))
    p.drawRoundedRect(panel, 18, 18)
    bars = [rng.uniform(0.25, 0.95) for _ in range(6)]
    for index, value in enumerate(bars):
        height = value * (panel.height() - 80)
        color = QColor(accent)
        color.setAlpha(255 if value == max(bars) else 130)
        p.setBrush(color)
        p.drawRoundedRect(QRectF(panel.left() + 36 + index * 62, panel.bottom() - 40 - height, 40, height), 8, 8)


def _font(pixels, *, bold=False):
    font = QFont()
    font.setFamilies(['Pretendard', 'Malgun Gothic'])
    font.setPixelSize(pixels)
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


DUSK = (('#1b1b3a', '#6d3b7c', '#f08a5d', '#f9d38c'), '#fff1c1', ('#8a5a8c', '#5b3a6e', '#33234a', '#17132a'))
DAWN = (('#27496d', '#6fa3c7', '#f6c9a3', '#fde7c5'), '#fff6dc', ('#7f9fb5', '#55788f', '#34526a', '#1b2e40'))
GREEN = (('#8fc9e8', '#c8e6f0', '#f4f1d0'), '#fffbe0', ('#8bb88f', '#5f9a72', '#3b7557', '#22503f'))
AUTUMN = (('#3d2c4d', '#b3545a', '#f2a65a', '#f7dba7'), '#fff0c9', ('#b5654a', '#8c3f3a', '#5e2a33', '#30192a'))
SEA_DUSK = (('#20264f', '#7b4b8e', '#f2836b', '#fbd28b'), '#ffe9b0', ('#3c4a82', '#0e1738', '#0b1026'))
SEA_DAY = (('#3e8fc4', '#9fd4ea', '#e9f6f2'), '#ffffff', ('#2f86b3', '#0d3b62', '#0a2c4a'))
SEA_DEEP = (('#03121f', '#06304a', '#0b5a72'), '#7ff0e0', ('#0a4d63', '#021420', '#010b13'))
SPACE_BLUE = (('#04040c', '#0b1030', '#161a45'), '#5b8def', '#7c3aed')
SPACE_RED = (('#070308', '#1f0d24', '#2b1233'), '#e2725b', '#c0392b')
SPACE_TEAL = (('#020a0d', '#06202b', '#0c3340'), '#39c5bb', '#2563eb')
CITY_BLUE = (('#0a0f2c', '#1d2a5c', '#4b3f72'), '#ffd98a', ('#16204a', '#0b1230', '#060a1c'))
CITY_PINK = (('#1a0b2e', '#5a1f5c', '#c2466b', '#f29e7a'), '#ffe2a6', ('#3a1846', '#220f30', '#120820'))
NORTH = (('#02060f', '#061a2b', '#0d2d3d'), ('#3ef0a0', '#6a5cff'), ('#0b1c26', '#040b11'))
NORTH_PINK = (('#05040f', '#12112e', '#1c2a4a'), ('#56f0c0', '#e85cc0'), ('#101a2c', '#05080f'))
SAND = (('#f3a65a', '#f7c98b', '#fbe3b8'), '#fff7df', ('#e09a55', '#c4763c', '#9a5530', '#6d3a24'))
SAND_NIGHT = (('#0b0c26', '#2a2356', '#6e4a7c'), '#f6e7c1', ('#5d4a78', '#3f3160', '#281f45', '#150f2a'))
JAZZ = (('#0c0812', '#1a1020'), ('#f59e0b', '#ef4444', '#f59e0b'), '#120b10')
RECITAL = (('#05070f', '#0d1326'), ('#60a5fa', '#e0e7ff', '#818cf8'), '#080b14')
SLIDE = (('#111827', '#1e1b4b'), '#818cf8', '#eef2ff')


# ── 데모 라이브러리 ────────────────────────────────────────────────────────────────────────────────────────
# (폴더, 파일 이름, 길이(분), 세로 픽셀, 장면, 팔레트, 태그)

VIDEOS = [
    ('영화', 'The Long Tide (2021).mkv', 108, 1080, ocean, SEA_DUSK, ('영화', '다시 볼 것')),
    ('영화', 'Northern Lights (2019).mkv', 96, 2160, aurora, NORTH, ('영화',)),
    ('영화', 'Paper Lanterns (2023).mkv', 124, 1080, city, CITY_PINK, ('영화', '나중에 보기')),
    ('영화', 'Glass Harbor (2018).mp4', 101, 720, city, CITY_BLUE, ('영화',)),
    ('다큐', '심해의 빛 1화.mkv', 52, 1080, ocean, SEA_DEEP, ('다큐', '해양')),
    ('다큐', '심해의 빛 2화.mkv', 49, 1080, ocean, SEA_DAY, ('다큐', '해양')),
    ('다큐', '심해의 빛 3화.mkv', 51, 1080, ocean, SEA_DUSK, ('다큐', '해양')),
    ('다큐', '심해의 빛 4화.mkv', 50, 1080, ocean, SEA_DEEP, ('다큐', '해양')),
    ('다큐', '우주로 가는 길 1화.mkv', 46, 2160, space, SPACE_BLUE, ('다큐', '우주')),
    ('다큐', '우주로 가는 길 2화.mkv', 44, 2160, space, SPACE_RED, ('다큐', '우주')),
    ('다큐', '우주로 가는 길 3화.mkv', 47, 2160, space, SPACE_TEAL, ('다큐', '우주')),
    ('여행', '아이슬란드 링로드 여행기.mp4', 38, 1080, aurora, NORTH_PINK, ('여행',)),
    ('여행', '알프스 트레킹 5일.mp4', 27, 1080, mountain, DAWN, ('여행', '산')),
    ('여행', '교토 가을 산책.mp4', 22, 1080, mountain, AUTUMN, ('여행',)),
    ('여행', '사하라 야간 캠핑.mp4', 31, 1080, desert, SAND_NIGHT, ('여행',)),
    ('여행', '제주 올레길 7코스.mp4', 19, 720, ocean, SEA_DAY, ('여행', '해변')),
    ('여행', '나미브 사막 횡단.mp4', 42, 1080, desert, SAND, ('여행',)),
    ('강의', '데이터 분석 입문 1강.mp4', 41, 1080, slide, SLIDE, ('강의', '배움')),
    ('강의', '데이터 분석 입문 2강.mp4', 44, 1080, slide, SLIDE, ('강의', '배움')),
    ('강의', '데이터 분석 입문 3강.mp4', 39, 1080, slide, SLIDE, ('강의', '배움')),
    ('강의', '데이터 분석 입문 4강.mp4', 46, 1080, slide, SLIDE, ('강의', '배움')),
    ('강의', '사진 구도 수업 - 풍경 편.mp4', 33, 1080, mountain, GREEN, ('강의', '사진')),
    ('강의', '사진 구도 수업 - 일몰 편.mp4', 29, 1080, mountain, DUSK, ('강의', '사진')),
    ('음악', '재즈 트리오 라이브.mkv', 74, 1080, stage, JAZZ, ('음악',)),
    ('음악', '피아노 리사이틀 실황.mkv', 88, 1080, stage, RECITAL, ('음악',)),
]
SLIDES = {
    '데이터 분석 입문 1강': ('1강 · 데이터와 친해지기', ('표로 보는 습관', '행과 열 읽기', '첫 그래프 그리기')),
    '데이터 분석 입문 2강': ('2강 · 깨끗한 데이터', ('결측값 찾기', '이상한 값 가려내기', '형식 맞추기')),
    '데이터 분석 입문 3강': ('3강 · 묶고 요약하기', ('그룹별 평균', '피벗으로 넓게 보기', '기간별 흐름')),
    '데이터 분석 입문 4강': ('4강 · 그래프로 말하기', ('막대와 선의 쓰임새', '색은 하나만 강조', '제목이 결론')),
}

# 영상 제목 → (언어, ((시작 초, 끝 초, 원어 대사, 한국어 번역 또는 다듬은 대사), ...))
LINES = {
    'The Long Tide (2021)': ('en', (
        (312, 316, 'You came back.', '돌아왔구나.'),
        (318, 323, 'The sea never forgets anything.', '바다는 아무것도 잊지 않아.'),
        (1204, 1209, "My father kept this lighthouse for forty years.", '아버지는 이 등대를 사십 년 동안 지키셨어.'),
        (1986, 1990, 'Is the boat ready?', '배는 준비됐어?'),
        (1991, 1997, 'We leave at first light, before the tide turns.', '물때가 바뀌기 전, 동틀 녘에 떠난다.'),
        (1998, 2003, 'And if the storm comes early?', '폭풍이 일찍 오면?'),
        (2004, 2009, 'Then we follow the light home.', '그럼 불빛을 따라 집으로 돌아오는 거지.'),
        (4410, 4416, 'Some things are worth the long way around.', '멀리 돌아갈 만한 일도 있는 법이야.'),
    )),
    'Northern Lights (2019)': ('en', (
        (640, 645, 'Look up. It only lasts a few minutes.', '위를 봐. 몇 분밖에 안 가.'),
        (2210, 2216, 'The sea was green that night, like the sky.', '그날 밤은 바다도 하늘처럼 초록빛이었어.'),
        (3980, 3985, 'I waited ten winters to see this.', '이걸 보려고 열 번의 겨울을 기다렸어.'),
    )),
    'Paper Lanterns (2023)': ('en', (
        (455, 460, 'Every lantern carries one wish.', '등불 하나에 소원 하나씩이야.'),
        (3020, 3026, "Let it go. That's how it reaches the sea.", '놓아 줘. 그래야 바다까지 가지.'),
    )),
    '심해의 빛 1화': ('ko', (
        (95, 101, '수심 천 미터, 햇빛이 닿지 않는 바다입니다', '수심 천 미터, 햇빛이 닿지 않는 바다입니다.'),
        (102, 108, '이곳의 생물들은 스스로 빛을 만듭니다', '이곳의 생물들은 스스로 빛을 만듭니다.'),
        (1310, 1317, '초롱아귀의 불빛은 먹이를 부르는 미끼입니다', '초롱아귀의 불빛은 먹이를 부르는 미끼입니다.'),
    )),
    '심해의 빛 2화': ('ko', (
        (210, 216, '산호초는 바다 면적의 일 퍼센트도 안 됩니다', '산호초는 바다 면적의 1퍼센트도 안 됩니다.'),
        (217, 224, '하지만 바다 생물 넷 중 하나가 여기에 삽니다', '하지만 바다 생물 넷 중 하나가 여기에 삽니다.'),
    )),
    '제주 올레길 7코스': ('ko', (
        (140, 146, '여기서부터는 바다를 오른쪽에 두고 걷습니다', '여기서부터는 바다를 오른쪽에 두고 걷습니다.'),
        (600, 605, '외돌개가 보이면 절반쯤 온 겁니다', '외돌개가 보이면 절반쯤 온 겁니다.'),
    )),
    '데이터 분석 입문 1강': ('ko', (
        (65, 71, '데이터를 보면 먼저 표로 펼쳐 보는 습관을 들이세요', '데이터를 보면 먼저 표로 펼쳐 보는 습관을 들이세요.'),
        (890, 896, '그래프는 질문 하나에 답 하나만 하면 됩니다', '그래프는 질문 하나에 답 하나만 하면 됩니다.'),
    )),
    '데이터 분석 입문 2강': ('ko', (
        (120, 127, '결측값은 지우기 전에 왜 비었는지부터 봅니다', '결측값은 지우기 전에 왜 비었는지부터 봅니다.'),
    )),
}
# 영상 제목 → ((시작 초, 끝 초 또는 None(지점), 메모, 태그), ...)
HIGHLIGHTS = {
    'The Long Tide (2021)': (
        (318, None, '첫 대사. 영화 전체를 요약하는 한 줄', '명대사'),
        (1204, 1262, '등대 내부 롱테이크', '촬영'),
        (1991, 2009, '출항 전 대화', '명대사'),
        (4410, None, '마지막 대사', '명대사'),
        (5530, 5648, '엔딩 시퀀스, 음악이 좋음', '음악'),
    ),
    'Northern Lights (2019)': ((640, 705, '오로라 첫 등장', '촬영'), (3980, None, '', '명대사')),
    '심해의 빛 1화': ((1310, 1372, '초롱아귀 사냥 장면', '해양'),),
    '데이터 분석 입문 1강': ((890, None, '그래프는 질문 하나에 답 하나', '배움'), (1520, 1600, '첫 그래프 실습', '배움')),
    '알프스 트레킹 5일': ((412, 470, '셋째 날 능선 풍경', '산'),),
    '재즈 트리오 라이브': ((1830, 2075, '베이스 솔로', '음악'),),
}
# 시청 기록: (영상 제목, 며칠 전, 본 비율). 하루에 여러 편, 최근 30일에 고르게.
VIEWINGS = [
    ('The Long Tide (2021)', 26, 1.0), ('The Long Tide (2021)', 9, 1.0), ('The Long Tide (2021)', 1, 0.34),
    ('Northern Lights (2019)', 19, 1.0), ('Paper Lanterns (2023)', 3, 0.42), ('Glass Harbor (2018)', 12, 1.0),
    ('심해의 빛 1화', 15, 1.0), ('심해의 빛 2화', 14, 1.0), ('심해의 빛 3화', 6, 0.55),
    ('우주로 가는 길 1화', 22, 1.0), ('우주로 가는 길 2화', 21, 1.0),
    ('아이슬란드 링로드 여행기', 17, 1.0), ('알프스 트레킹 5일', 8, 1.0), ('알프스 트레킹 5일', 2, 1.0),
    ('교토 가을 산책', 5, 1.0), ('사하라 야간 캠핑', 24, 0.3), ('제주 올레길 7코스', 11, 1.0),
    ('데이터 분석 입문 1강', 13, 1.0), ('데이터 분석 입문 2강', 10, 1.0), ('데이터 분석 입문 3강', 4, 0.6),
    ('사진 구도 수업 - 풍경 편', 7, 1.0), ('재즈 트리오 라이브', 18, 1.0), ('재즈 트리오 라이브', 6, 0.7),
    ('재즈 트리오 라이브', 0, 0.5), ('피아노 리사이틀 실황', 28, 1.0), ('피아노 리사이틀 실황', 2, 0.25),
    # 지난 기간과 견줄 기록
    ('The Long Tide (2021)', 44, 1.0), ('Glass Harbor (2018)', 38, 0.8), ('심해의 빛 1화', 51, 1.0),
    ('우주로 가는 길 1화', 47, 1.0), ('교토 가을 산책', 33, 1.0), ('재즈 트리오 라이브', 40, 1.0),
    ('데이터 분석 입문 1강', 36, 0.7), ('사진 구도 수업 - 풍경 편', 55, 1.0),
]


# 받아쓰기를 기다리는 영상 → 길이(분)
WAITING = {Path(name).stem: minutes for _folder, name, minutes, *_ in VIDEOS
           if Path(name).stem in ('Glass Harbor (2018)', '심해의 빛 3화', '심해의 빛 4화', '우주로 가는 길 1화',
                                  '재즈 트리오 라이브')}


def build_videos(directory, ffmpeg):
    """장면 그림 한 장을 길이만큼 늘인 실제 영상 파일을 만든다(정지 그림, 무음). 이미 있는 파일은 다시 쓴다."""
    folders, commands = [], []
    for index, (folder, name, minutes, height, scene, palette, _tags) in enumerate(VIDEOS):
        target = directory / '영상' / folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.parent not in folders:
            folders.append(target.parent)
        if target.exists():
            continue
        image = QImage(W, H, QImage.Format.Format_RGB32)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rng = random.Random(index * 7919 + 11)
        if scene is slide:
            scene(painter, rng, palette, *SLIDES[target.stem])
        else:
            scene(painter, rng, palette)
        painter.end()
        still = directory / f'still-{index}.png'
        image.save(str(still))
        # 20초에 한 장이라 두 시간짜리도 몇백 장이다. 소리 시계로 재생 위치가 흐르도록 무음 트랙을 넣는다.
        commands.append((still, [
            str(ffmpeg), '-v', 'error', '-loop', '1', '-framerate', '1/20', '-i', str(still),
            '-f', 'lavfi', '-i', 'anullsrc=r=8000:cl=mono', '-t', str(minutes * 60 + index * 7 % 60),
            '-vf', f'scale={height * 16 // 9}:{height}:flags=lanczos', '-c:v', 'libx264', '-preset', 'veryfast',
            '-tune', 'stillimage', '-g', '15', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '8k',
            '-y', str(target.with_suffix('.part' + target.suffix))], target))

    def encode(job):
        still, command, target = job
        subprocess.run(command, check=True)
        Path(command[-1]).rename(target)
        still.unlink()

    with ThreadPoolExecutor(os.cpu_count() or 2) as pool:
        list(pool.map(encode, commands))
    return folders


class Transcriber:
    def transcribe(self, path, spoken_language, *, cancellation, progress=None, **_options):
        if Path(path).stem not in LINES:
            # 대기열 화면에 보일 "받아쓰는 중" 영상. 37%에서 끝날 때까지 머문다.
            if progress is not None:
                progress(WAITING[Path(path).stem] * 60 * 0.37)
            cancellation.wait()
            raise TranscriberCancelled()
        language, lines = LINES[Path(path).stem]
        return TranscriberResult(language, tuple(TranscriptSegment(start, end, text) for start, end, text, _ in lines),
                                 model='large-v3-turbo')


class Translator:
    def translate(self, lines, spoken_language, **_options):
        answers = {original: answer for _, script in LINES.values() for _, _, original, answer in script}
        return tuple(TranslatedLine(line.id, answers[line.text]) for line in lines)


def seed(core, folders, now):
    for folder in folders:
        core.add_watched_folder(folder)
    core.scan()
    while core.fill_next_resolution(cancellation=_never).state not in ('exhausted', 'cancelled'):
        pass
    videos = {video.title: video for video in core.videos()}
    assert len(videos) == len(VIDEOS), f'등록된 영상 {len(videos)}개'
    for _folder, name, _minutes, _height, _scene, _palette, tags in VIDEOS:
        for tag in tags:
            core.add_video_tag(videos[Path(name).stem].id, tag)
    for title, entries in HIGHLIGHTS.items():
        core.switch_to(videos[title].id)
        for start, end, note, tag in entries:
            core.playback.report(start, seeked=True)
            core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
            highlight = next(h for h in core.highlights(videos[title].id) if h.start == start)
            core.update_highlight(highlight.id, start=start, end=end, note=note)
            core.add_highlight_tag(highlight.id, tag)
    core.end_playback()
    for title in LINES:
        core.request_subtitles(videos[title].id)
    while core.process_next_subtitle() is not None:
        pass
    while core.process_next_translation() is not None:
        pass
    rows = []
    for index, (title, days, ratio) in enumerate(VIEWINGS):
        video = videos[title]
        when = (now - timedelta(days=days, hours=1 + index % 5, minutes=index * 13 % 60)).isoformat()
        seconds = round(video.duration * ratio) if ratio < 1 else video.duration
        rows.append((video.id, video.duration, when, when, when, json.dumps([[0, seconds]]), seconds))
    with sqlite3.connect(core.database) as db:
        # 하이라이트를 넣느라 생긴 재생 기록은 지우고 데모 시청 기록만 남긴다.
        db.execute('DELETE FROM viewings')
        db.executemany('INSERT INTO viewings (video_id,duration,started_at,updated_at,ended_at,intervals,last_position)'
                       ' VALUES (?,?,?,?,?,?,?)', rows)
    db.close()
    # 대기열 화면에 보일 요청. 첫 영상은 앱이 뜬 뒤 "받아쓰는 중"으로 머물고 나머지는 기다린다.
    for title in WAITING:
        core.request_subtitles(videos[title].id)
    return videos


class _Never:
    def is_set(self):
        return False


_never = _Never()


def settle(milliseconds=150):
    loop = QEventLoop()
    QTimer.singleShot(milliseconds, loop.quit)
    loop.exec()


def wait(predicate, label, seconds=30):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f'대기 시간 초과: {label}')
        settle(30)


def main():
    app = QApplication([])
    directory = args.demo or Path(tempfile.mkdtemp(prefix='readme-demo-'))
    data = Path(tempfile.mkdtemp(prefix='readme-data-'))
    if sys.platform != 'win32':
        # 표시 가속이 없는 X 서버에서는 mpv가 따로 창을 띄운다. 넘겨받은 창 안에 그리는 출력으로 고정한다.
        import mpv

        from my_video_manager.theme import BUNDLED_FONT, QT_FONT_DIRECTORY

        class EmbeddedMPV(mpv.MPV):
            def __init__(self, *arguments, **options):
                # 자막 글꼴도 함께 고정한다. Linux에는 한글을 그릴 맑은 고딕이 없다.
                super().__init__(*arguments, vo='x11', ao='null', sub_font=BUNDLED_FONT,
                                 sub_fonts_dir=str(QT_FONT_DIRECTORY), **options)

        mpv.MPV = EmbeddedMPV
    try:
        media = FFmpegMediaReader()
        from my_video_manager.theme import use_bundled_font
        use_bundled_font(app)
        folders = build_videos(directory, media.ffmpeg)
        now = datetime.now(timezone.utc)
        core = AppCore(media=media, clock=lambda: now, database=data / 'library.sqlite3',
                       transcriber=Transcriber(), translator=Translator())
        videos = seed(core, folders, now)
        window = MainWindow(core, update_check_options=dict(startup_delay_ms=600_000))
        window.move(0, 0)
        window.resize(1100, 720)
        window.show()
        window.raise_()
        window.activateWindow()
        host = window.web_host
        args.output.mkdir(parents=True, exist_ok=True)

        def js(code):
            values = []
            host.engine_page.runJavaScript(f'JSON.stringify({code})', values.append)
            wait(lambda: bool(values), code[:60])
            return None if values[0] in ('', None) else json.loads(values[0])

        def shot(name):
            settle(700)
            area = window.geometry()
            image = window.screen().grabWindow(0, area.x(), area.y(), area.width(), area.height())
            assert image.save(str(args.output / f'{name}.png')), name
            print(f'{name}.png {image.width()}×{image.height()}')

        def show(tab, ready):
            window.navigate_web_tab(tab)
            wait(lambda: js(ready), f'{tab} 화면')

        hero = videos['The Long Tide (2021)']
        wait(lambda: js("document.querySelectorAll('img').length") >= 6, '라이브러리 카드')
        wait(lambda: any(item.state == 'transcribing' for item in core.subtitle_queue()), '받아쓰는 중')
        js(f"(document.getElementById('video-{hero.id}').click(), true)")
        wait(lambda: js("document.body.innerText.includes('번역: 8/8줄')"), '상세 정보')
        shot('library')
        show('recommend', "document.body.innerText.includes('이어 보기')")
        shot('recommend')
        show('reel', "document.body.innerText.includes('처음부터 차례 재생')")
        shot('reel')
        window.navigate_web_tab('search')
        host.controllers['search'].bridge.find('바다')
        js("""(() => { const input = document.getElementById('search-query');
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, '바다');
            input.dispatchEvent(new Event('input', {bubbles: true})); return true })()""")
        wait(lambda: js("document.querySelectorAll('#search-results [role=option]').length") >= 5, '검색 결과')
        js("(document.activeElement.blur(), true)")  # 깜박이는 입력 커서가 글자에 겹쳐 찍히지 않게 한다.
        shot('search')
        show('queue', "document.body.innerText.includes('받아쓰는 중')")
        shot('queue')
        show('statistics', "document.body.innerText.includes('일별 시청')")
        js("""([...document.querySelectorAll('main *')].find(node => !node.children.length
            && node.textContent.trim() === '일별 시청').scrollIntoView({block: 'center'}), true)""")
        shot('statistics')
        window.navigate_web_tab('library')
        settle(300)
        window.play(hero.id)
        wait(lambda: core.playback.position > 0, '재생 시작')
        wait(lambda: core.seek_preview(hero.id, 5240) is not None, '미리보기 장면', 120)
        window.player.seek_to(1992)
        settle(1500)
        if core.playback_subtitle_language == 'original':
            window.playback_page.run_command(Command(CommandType.TOGGLE_SUBTITLE_LANGUAGE))
        settle(1500)
        progress = window.playback_page.progress
        QTest.mouseMove(progress, QPoint(round(progress.width() * 5240 / hero.duration), 7))
        wait(lambda: progress.preview.isVisible(), '미리보기 팝업')
        shot('playback')
        window.end_playback()
        core.stop_subtitle_processing()
        settle(300)
        window.tray.quitting = True
        window.close()
    finally:
        shutil.rmtree(data, ignore_errors=True)
        if args.demo is None:
            shutil.rmtree(directory, ignore_errors=True)


main()
