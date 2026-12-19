"""Versioned, portable POV assets. Only explicit build calls emit firmware files.

Pixels are stored in playback order [time][LED][RGB], with LED 0 at the grip.
Direction reversal belongs to the runtime binding, not to image mirroring.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

from PIL import Image, ImageDraw, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parents[1]
FIRMWARE = PROJECT / '2.Firmware/MugglesWand-src'
FONT = ROOT / 'assets/fonts/DejaVuSans-Bold.ttf'
BUILTIN_FILE = ROOT / 'assets/pov-builtins.json'
MONO_FILE = ROOT / 'assets/pov-builtins-mono.json'
MONO_HASH = 'b7878c5c0bdd8464aae9f6174b0100131cba3e50ba4a8c93068254378eb310bb'
PALETTES = {
    'builtin.lumos': ('#AE0001', '#FFBE29'),
    'builtin.nox': ('#FFDB00', '#E5A000'),
    'builtin.star': ('#368CFF', '#72D7FF', '#A855F7'),
}
WIDTH, MAX_ROWS, MAX_CUSTOM = 41, 128, 8
BUILTIN_IDS = ('builtin.muggleswand', 'builtin.star', 'builtin.rainbow', 'builtin.lumos', 'builtin.nox')
DIRECTIONS = ('v_left_right', 'h_top_down')


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _asset_identity(asset):
    return {key: asset[key] for key in ('id', 'name', 'builtin', 'direction', 'rows', 'width', 'brightness', 'pixels')}


def _seal(asset):
    asset['sha256'] = hashlib.sha256(_encode(_asset_identity(asset))).hexdigest()
    return asset


def _library_hash(assets):
    return hashlib.sha256(_encode([{'id': a['id'], 'sha256': a['sha256']} for a in assets])).hexdigest()


def _checked_assets(library):
    """Check the actual pixels before comparing any claimed library identity."""
    if not isinstance(library, dict) or library.get('schema_version') != 1:
        raise ValueError('光绘库格式或版本不受支持')
    assets = library.get('assets')
    if not isinstance(assets, list) or not 5 <= len(assets) <= 5 + MAX_CUSTOM:
        raise ValueError('须保留五款内置光绘，自定义图案最多 8 个')
    ids = set()
    for index, a in enumerate(assets):
        if not isinstance(a, dict):
            raise ValueError('光绘记录无效')
        ident = a.get('id', '')
        if not isinstance(ident, str) or not re.fullmatch(r'[a-z][a-z0-9._-]{0,55}', ident) or ident in ids:
            raise ValueError('光绘标识无效或重复')
        ids.add(ident)
        name = a.get('name')
        if not isinstance(name, str) or not name.strip() or len(name.encode('utf-8')) > 96 or any(ord(c) < 32 for c in name):
            raise ValueError('图案名称须为 1～96 字节的可显示文字')
        if a.get('builtin') is not (index < 5) or ident.startswith('builtin.') != (index < 5):
            raise ValueError('内置图案标记无效')
        if a.get('direction') not in DIRECTIONS or a.get('width') != WIDTH:
            raise ValueError('光绘方向或灯珠数无效')
        rows = a.get('rows')
        if type(rows) is not int or not 2 <= rows <= MAX_ROWS:
            raise ValueError('光绘扫描帧数须为 2～128')
        if type(a.get('brightness')) is not int or not 0 <= a['brightness'] <= 255:
            raise ValueError('光绘亮度无效')
        pixels = a.get('pixels')
        if not isinstance(pixels, list) or len(pixels) != rows:
            raise ValueError('光绘帧数与数据不符')
        for row in pixels:
            if not isinstance(row, list) or len(row) != WIDTH:
                raise ValueError('光绘每帧必须包含 41 颗灯')
            for rgb in row:
                if not isinstance(rgb, list) or len(rgb) != 3 or any(type(c) is not int or not 0 <= c <= 255 for c in rgb):
                    raise ValueError('光绘 RGB 数据无效')
        if a.get('sha256') != hashlib.sha256(_encode(_asset_identity(a))).hexdigest():
            raise ValueError(f"光绘内容校验失败：{name}")
    if library.get('pov_library_sha256') != _library_hash(assets):
        raise ValueError('光绘库摘要不匹配')
    return assets


def private_root():
    return Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'MugglesWand' / 'private-assets'


def _read_json(path):
    if path.stat().st_size > 2_500_000:
        raise ValueError('光绘库文件超过允许大小')
    return json.loads(path.read_text(encoding='utf-8'))


def private_releases():
    """Only a locally provisioned, pinned pair can authorize alternate built-ins.

    The index is outside the checkout and is never created by import or preview.
    """
    folder = private_root()
    manifest = folder / 'index.json'
    if not manifest.is_file():
        return {}
    index = _read_json(manifest)
    if not isinstance(index, dict) or index.get('version') != 1:
        raise ValueError('本机私有光绘清单无效，请检查备份')
    pair = {}
    for edition, public in (('color', BUILTIN_FILE), ('mono', MONO_FILE)):
        library = _read_json(folder / public.name)
        assets = _checked_assets(library)
        if (len(assets) != 5 or library['pov_library_sha256'] != index.get(edition)
                or _library_hash(assets[:3]) != _library_hash(_read_json(public)['assets'][:3])):
            raise ValueError('私有内置光绘与本机清单不一致，请检查备份')
        pair[edition] = library
    if ([a['id'] for a in pair['color']['assets']] != [a['id'] for a in pair['mono']['assets']]
            or index['color'] == index['mono']):
        raise ValueError('私有内置光绘的彩色与单色版本不配套')
    return pair


def _edition_for(assets):
    digest = _library_hash(assets[:5])
    if digest == MONO_HASH:
        return 'mono'
    if digest == _read_json(BUILTIN_FILE)['pov_library_sha256']:
        return 'color'
    for edition, library in private_releases().items():
        if library['pov_library_sha256'] == digest:
            return 'private-' + edition
    raise ValueError('内置光绘不匹配，请核对本机备份或复制为自定义图案')


def validate_library(library):
    _edition_for(_checked_assets(library))
    return copy.deepcopy(library)


def _library(assets):
    return {'schema_version': 1, 'pov_library_sha256': _library_hash(assets), 'assets': assets}


def builtin_library():
    return validate_library(json.loads(BUILTIN_FILE.read_text(encoding='utf-8')))


def mono_library():
    library = load_library(MONO_FILE)
    if library['pov_library_sha256'] != MONO_HASH:
        raise ValueError('旧版内置光绘备份校验失败')
    return library


def is_mono_library(library):
    return _edition_for(library['assets']).endswith('mono')


def color_library(library):
    """Explicitly upgrade only the five built-ins, preserving custom IDs and pixels."""
    old = validate_library(library)
    edition = _edition_for(old['assets'])
    if not edition.endswith('mono'):
        return old
    target = private_releases()['color'] if edition == 'private-mono' else builtin_library()
    return validate_library(_library(target['assets'] + old['assets'][5:]))


def migrate_working_library(path):
    path = Path(path)
    if path.name != 'pov-library.json' or path.parent.name != '.gesture-trainer':
        raise ValueError('只能迁移工作库，不能修改历史部署副本')
    old = load_library(path)
    new = color_library(old)
    if old == new:
        return new, None
    backup = path.with_name('pov-library-mono-' + old['pov_library_sha256'] + '.json')
    if not backup.exists():
        # Preserve the original bytes, even its non-identity metadata.
        with backup.open('xb') as out:
            out.write(path.read_bytes())
            out.flush()
            os.fsync(out.fileno())
    if load_library(backup) != old or load_library(path) != old:
        raise ValueError('光绘库在迁移期间改变，已保留原文件')
    save_library(path, new)
    return load_library(path), backup


def load_library(path):
    return validate_library(_read_json(Path(path)))


def save_library(path, library):
    value = validate_library(library)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(_encode(value))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return value


def _make(image, name, *, rows=128, direction='v_left_right', mirror=False, source=None):
    if type(rows) is not int or not 2 <= rows <= MAX_ROWS or direction not in DIRECTIONS:
        raise ValueError('光绘扫描帧数须为 2～128，方向须为横杖或竖杖')
    if not isinstance(name, str) or not name.strip():
        raise ValueError('请填写图案名称')
    image = image.convert('RGBA')
    # Composite transparency before resampling: invisible RGB must not leak.
    flat = Image.new('RGB', image.size, 'black')
    flat.paste(image, mask=image.getchannel('A'))
    size = (rows, WIDTH) if direction == 'v_left_right' else (WIDTH, rows)
    flat = ImageOps.contain(flat, (size[0]-2, size[1]-2), Image.Resampling.LANCZOS)
    canvas = Image.new('RGB', size, 'black')
    canvas.paste(flat, ((size[0]-flat.width)//2, (size[1]-flat.height)//2))
    if mirror:
        canvas = ImageOps.mirror(canvas)
    # Both layouts keep LED0 at the grip: bottom for vertical, right for horizontal.
    pixels = [[list(canvas.getpixel((i, WIDTH-1-j) if direction == 'v_left_right' else (WIDTH-1-j, i)))
               for j in range(WIDTH)] for i in range(rows)]
    asset = {'id': 'custom.' + uuid.uuid4().hex, 'name': name.strip(), 'builtin': False,
             'direction': direction, 'rows': rows, 'width': WIDTH, 'brightness': 64,
             'pixels': pixels, 'source': source or {}, 'mirror': bool(mirror)}
    return _seal(asset)


def make_text_asset(text, name=None, font_path=None, color='#ffffff', rows=128, direction='v_left_right', mirror=False):
    if not isinstance(text, str) or not text.strip() or len(text) > 80 or any(ord(c) < 32 for c in text):
        raise ValueError('请输入 1～80 个可显示字符，使用单行文字')
    font_path = Path(font_path or FONT)
    if not font_path.is_file():
        raise ValueError('字体文件不存在')
    font = ImageFont.truetype(str(font_path), 96)
    absent = font.getmask('\U0010ffff')
    missing = [c for c in set(text) if not c.isspace() and (font.getmask(c).size, bytes(font.getmask(c))) == (absent.size, bytes(absent))]
    if missing:
        raise ValueError('所选字体缺少字符：' + ''.join(sorted(missing)) + '；请选择包含这些字形的字体')
    box = font.getbbox(text)
    if box[2] <= box[0] or box[3] <= box[1]:
        raise ValueError('文字没有可绘制内容')
    image = Image.new('RGBA', (box[2]-box[0]+8, box[3]-box[1]+8), (0, 0, 0, 255))
    ImageDraw.Draw(image).text((4-box[0], 4-box[1]), text, fill=color, font=font)
    available = (rows-2, WIDTH-2) if direction == 'v_left_right' else (WIDTH-2, rows-2)
    rendered = ImageOps.contain(image, available, Image.Resampling.LANCZOS)
    if rendered.height < 12 or rendered.width / len(text.strip()) < 5:
        raise ValueError('文字在 41 灯点阵里会过小；请缩短内容、换更窄的字体或分成两张光绘')
    return _make(image, name or text, rows=rows, direction=direction, mirror=mirror,
                 source={'kind': 'text', 'text': text, 'font': font_path.name,
                         'font_sha256': hashlib.sha256(font_path.read_bytes()).hexdigest(), 'color': color})


def make_image_asset(path, name=None, rows=128, direction='v_left_right', mirror=False, remove_bg=False, **_):
    with Image.open(path) as opened:
        if getattr(opened, 'n_frames', 1) != 1:
            raise ValueError('本版仅支持静态图片，请先导出需要的一帧')
        if opened.width * opened.height > 24_000_000:
            raise ValueError('图片过大，请先缩小到 2400 万像素以内')
        image = ImageOps.exif_transpose(opened).convert('RGBA')
    if remove_bg:
        corners = [image.getpixel(p)[:3] for p in [(0,0),(image.width-1,0),(0,image.height-1),(image.width-1,image.height-1)]]
        bg = [sum(c[i] for c in corners)/4 for i in range(3)]
        image.putdata([(*p[:3], 0) if sum((p[i]-bg[i])**2 for i in range(3)) <= 40**2 else p for p in image.getdata()])
    return _make(image, name or Path(path).stem, rows=rows, direction=direction, mirror=mirror,
                 source={'kind': 'image', 'file': Path(path).name, 'sha256': hashlib.sha256(Path(path).read_bytes()).hexdigest()})


def asset_image(asset):
    rows = asset['rows']
    vertical = asset['direction'] == 'v_left_right'
    im = Image.new('RGB', (rows, WIDTH) if vertical else (WIDTH, rows))
    for i, row in enumerate(asset['pixels']):
        for j, color in enumerate(row):
            im.putpixel((i, WIDTH-1-j) if vertical else (WIDTH-1-j, i), tuple(color))
    return im


def add_asset(library, asset):
    value = validate_library(library)
    if asset.get('builtin') or asset.get('id', '').startswith('builtin.'):
        asset = copy.deepcopy(asset)
        asset.update(id='custom.'+uuid.uuid4().hex, builtin=False, name=asset['name']+' 副本')
        _seal(asset)
    if len(value['assets']) >= 5 + MAX_CUSTOM:
        raise ValueError('自定义光绘已达到 8 个上限')
    return validate_library(_library(value['assets'] + [copy.deepcopy(asset)]))


def remove_asset(library, ident, bound_ids=()):
    value = validate_library(library)
    if ident in {a['id'] for a in value['assets'][:5]}:
        raise ValueError('内置光绘不能删除')
    if ident in set(bound_ids):
        raise ValueError('此图案仍被手势引用，请先解除或改绑')
    if not any(a['id'] == ident for a in value['assets']):
        raise ValueError('图案不存在')
    return validate_library(_library([a for a in value['assets'] if a['id'] != ident]))


def write_firmware_catalog(firmware_dir, library):
    """Called only for a build snapshot, or to generate checked-in built-in assets."""
    value = validate_library(library)
    app = Path(firmware_dir) / 'src/APP'
    if not (app / 'APP_POVPatterns.h').is_file():
        raise ValueError('固件缺少原版光绘图案，不能制作光绘固件')
    lines = ['// Generated by pov_library.py; image arrays are immutable.', '#pragma once',
             '#include "HAL/WS2812_Animation/AnimPOV.hpp"',
             'struct PovAsset { const char *id; const char *sha256; bool builtin; const char *direction; uint8_t brightness; POVPatternInfo pattern; };']
    for index, a in enumerate(value['assets']):
        lines.append(f'static const CRGB kPovAsset{index}[{a["rows"]}][41] = {{')
        for row in a['pixels']:
            lines.append('  {' + ','.join('CRGB(%d,%d,%d)' % tuple(p) for p in row) + '},')
        lines.append('};')
    lines.append('static const PovAsset kPovAssets[] = {')
    for index, a in enumerate(value['assets']):
        pointer = f'&kPovAsset{index}[0][0]'
        # JSON string escaping is also valid for these C++ string literals.
        s = lambda text: json.dumps(text, ensure_ascii=False)
        lines.append('  {' + f'{s(a["id"])},{s(a["sha256"])},{str(a["builtin"]).lower()},{s(a["direction"])},{a["brightness"]},'
                     + '{' + f'{s(a["name"])},{pointer},{a["rows"]},41' + '}},')
    lines += ['};', '#define POV_ASSET_COUNT (sizeof(kPovAssets)/sizeof(kPovAssets[0]))',
              '#define POV_LIBRARY_SHA256 "' + value['pov_library_sha256'] + '"', '']
    (app/'APP_POVCatalog.h').write_text('\n'.join(lines), encoding='utf-8')
    save_library(app/'pov-library.json', value)
    return value['pov_library_sha256']


def colorize_builtin(asset):
    """Use the original grayscale antialiasing mask in viewer coordinates."""
    palette = PALETTES[asset['id']]
    colors = [tuple(bytes.fromhex(stop[1:])) for stop in palette]
    mask = asset_image(asset)
    if any(r != g or r != b for r, g, b in mask.getdata()):
        raise ValueError('渐变必须由原始灰度点阵生成')
    # Clamp the faint antialiasing halo to the first/last color so that the
    # solid strokes, not the blank margins, span the requested gradient.
    bounds = mask.getchannel('R').point(lambda v: 255 if v >= 128 else 0).getbbox()
    horizontal = asset['id'] == 'builtin.star'
    axis = 0 if horizontal else 1
    lo, hi = bounds[axis], bounds[axis+2]-1
    result = copy.deepcopy(asset)
    for x, column in enumerate(result['pixels']):
        for led, (level, _, _) in enumerate(column):
            pos = x if horizontal else WIDTH - 1 - led
            t = min(1., max(0., (pos-lo)/max(1, hi-lo))) * (len(colors)-1)
            i = min(int(t), len(colors)-2)
            f = t-i
            column[led] = [round(level*((1-f)*a + f*b)/255)
                           for a,b in zip(colors[i], colors[i+1])]
    result['gradient'] = dict(colors=list(palette), axis='x' if horizontal else 'y')
    if result.get('source', {}).get('kind') == 'text':
        result['source']['color'] = palette[0]
    return _seal(result)


def generate_builtin_assets():
    """Regenerate only public desktop assets. The build step owns firmware output."""
    source = (FIRMWARE/'src/APP/APP_POVPatterns.h').read_text()
    assets = []
    for name, symbol, rows, direction in [('MugglesWand','kPovMugglesWand',87,'v_left_right'),
                                         ('Star','kPovStar',44,'v_left_right'),
                                         ('Rainbow','kPovRainbow',70,'v_left_right')]:
        match = re.search(r'\b'+symbol+r'\s*\[[^;]*?=\s*\{(.*?)\n\};', source, re.S)
        if not match:
            raise ValueError('找不到原图案 '+symbol)
        colors = [list(map(int, p)) for p in re.findall(r'CRGB\((\d+),\s*(\d+),\s*(\d+)\)', match[1])]
        if len(colors) != rows*41:
            raise ValueError('原图案数据尺寸不符')
        assets.append(_seal({'id': BUILTIN_IDS[len(assets)], 'name': name, 'builtin': True,
                             'direction': direction, 'rows': rows, 'width': 41, 'brightness': 255,
                             'pixels': [colors[i:i+41] for i in range(0,len(colors),41)]}))
    for text in ('Lumos', 'Nox'):
        asset = make_text_asset(text)
        asset.update(id='builtin.'+text.lower(), builtin=True)
        assets.append(_seal(asset))
    if _library_hash(assets) != MONO_HASH:
        raise ValueError('原始字形或图案与已发布灰度版不同，拒绝覆盖')
    value = _library([colorize_builtin(a) if a['id'] in PALETTES else a for a in assets])
    MONO_FILE.write_bytes(_encode(_library(assets)))
    BUILTIN_FILE.write_bytes(_encode(value))
    return value


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--generate-builtins', action='store_true')
    args = parser.parse_args()
    if args.generate_builtins:
        print(generate_builtin_assets()['pov_library_sha256'])
