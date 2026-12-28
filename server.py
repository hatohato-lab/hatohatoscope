# -*- coding: utf-8 -*-
"""hatohatoscope のサーバー（Python + Flask）。

画面（all.html）が呼ぶ窓口（ツリー・配信・保存・git・全文検索・図・ブックマーク・閲覧範囲）をすべて提供する。

使い方:
    1) api/config.example.json を api/config.json にコピーして root を書き換える
       （閲覧フォルダを足すなら api/roots.example.json → api/roots.json も）
    2) pip install flask
    3) python server.py
    4) ブラウザで http://localhost:8765/all.html
       （config.json の port を 80 に、urlPrefixes を ["/mydocs"] にすると、
         http://localhost/mydocs/all.html でも開ける）

セキュリティ上の前提は README のとおり: 認証は無く、127.0.0.1 限定の待受だけが守り。
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from functools import wraps
from urllib.parse import urlsplit

from flask import Flask, Response, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

# pythonw（窓なし）で動くとき、git や java を起動するたびに黒い窓が一瞬出るのを防ぐ。Windows 以外では 0 で何もしない
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# ---------------------------------------------------------------- 設定の読み込み

def load_config():
    path = os.path.join(BASE_DIR, 'api', 'config.json')
    if not os.path.isfile(path):
        return None
    with open(path, encoding='utf-8') as f:
        return json.load(f)


ROOTS_FILE = os.path.join(BASE_DIR, 'api', 'roots.json')


def load_roots():
    if not os.path.isfile(ROOTS_FILE):
        return []
    with open(ROOTS_FILE, encoding='utf-8') as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def norm(p):
    """比較用の正規化（区切りを / に・小文字化）。"""
    return p.replace('\\', '/').rstrip('/').lower()


def allowed_roots(config):
    roots = []
    real = os.path.realpath(config['root'])
    roots.append(norm(real))
    for er in load_roots():
        if 'path' in er and os.path.isdir(er['path']):
            roots.append(norm(os.path.realpath(er['path'])))
    return roots


def under_allowed(path_n, roots):
    return any(path_n == ar or path_n.startswith(ar + '/') for ar in roots)


UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)

# ---------------------------------------------------------------- 書き換えの窓口の守り

# 書き換えの窓口は、ビューアの画面からの依頼だけを受ける（2026-10-31 追加）。
# 認証が無いため、ほかのサイトのページが <form> で送った保存や名前の変更も、これまでそのまま通っていた。
# 画面は書き換えの依頼に X-Hatohatoscope の見出しを付ける。ほかのサイトのページは、ブラウザの決まりで
# この見出しを付けて送れない（付けると先に問い合わせが来て、このサーバーは許可を返さない）。
# 名前の付け替え（DNS rebinding）でこのサーバーに見せかける手口は、Host と Origin が localhost でないことで断る。
LOCAL_NAMES = ('localhost', '127.0.0.1', '::1')


def from_viewer():
    if request.headers.get('X-Hatohatoscope') != '1':
        return False
    if urlsplit('//' + (request.host or '')).hostname not in LOCAL_NAMES:
        return False
    origin = request.headers.get('Origin')
    return origin is None or urlsplit(origin).hostname in LOCAL_NAMES


def viewer_only(fn):
    """書き換えの窓口に付ける。調べるのは POST だけ（ブックマークの GET は読むだけなので通す）。"""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if request.method == 'POST' and not from_viewer():
            return Response('NG: ビューアの画面からの依頼ではないため断りました', status=403, mimetype='text/plain')
        return fn(*args, **kwargs)
    return wrapped

# ---------------------------------------------------------------- URL の頭の名前（/mydocs/ 等）

class StripPrefix:
    """/mydocs/all.html のように、頭に名前が付いた URL でも同じ窓口につなぐ（2026-09-29 追加）。

    以前から使っている URL（/mydocs/・/hatohatoscope/）を、そのまま使い続けるためのもの。
    all.html は窓口を相対パスで呼ぶので、頭の名前を外せば既存のルートがそのまま当たる。
    名前は config.json の urlPrefixes で指定する（無ければ何もしない）。
    """

    def __init__(self, wsgi_app, prefixes):
        self.wsgi_app = wsgi_app
        if not isinstance(prefixes, (list, tuple)):   # null や文字列の書き間違いで起動を止めない
            prefixes = []
        self.prefixes = ['/' + p.strip('/') for p in prefixes if isinstance(p, str) and p.strip('/')]

    def __call__(self, environ, start_response):
        path = environ.get('PATH_INFO', '')
        low = path.lower()
        for pre in self.prefixes:
            if low == pre.lower():
                # 末尾の / が無いときは / 付きへ転送する（相対パスの基点を /mydocs/ にそろえる）
                qs = environ.get('QUERY_STRING', '')
                start_response('301 Moved Permanently', [('Location', path + '/' + ('?' + qs if qs else ''))])
                return [b'']
            if low.startswith(pre.lower() + '/'):
                environ['SCRIPT_NAME'] = environ.get('SCRIPT_NAME', '') + path[:len(pre)]
                environ['PATH_INFO'] = path[len(pre):]
                break
        return self.wsgi_app(environ, start_response)


app.wsgi_app = StripPrefix(app.wsgi_app, (load_config() or {}).get('urlPrefixes'))

# ---------------------------------------------------------------- 画面と静的ファイル

@app.route('/')
@app.route('/all.html')
def page():
    return send_from_directory(BASE_DIR, 'all.html')


@app.route('/img/<path:name>')
def img(name):
    return send_from_directory(os.path.join(BASE_DIR, 'img'), name)

# ---------------------------------------------------------------- ツリー一覧

TREE_CACHE = os.path.join(tempfile.gettempdir(), 'hhscope_py_alltree_cache.json')
# 増分スキャン用の台帳：フォルダごとの一覧（名前・種別・サイズ）を「フォルダの更新時刻」付きで覚える。
# 直下の増減・改名は更新時刻で検知できる。sizeは画面未使用のため古くてもよい（2026-09-05 追加）
DIR_CACHE_FILE = os.path.join(tempfile.gettempdir(), 'hhscope_py_dircache.json')


def scan_directory(path, exclude, max_depth, depth=0, exclude_files=(), dcache=None, seen=None, dirty=None):
    result = []
    if dcache is None:
        dcache, seen, dirty = {}, set(), [False]
    if max_depth > 0 and depth >= max_depth:
        return result
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return result
    ent = dcache.get(path)
    if ent and ent[0] == mt:
        listing = ent[1]
    else:
        # 台帳が古い時だけ実際に読み直す。os.scandir は一覧と同時に種別・サイズが取れて速い
        listing = []
        try:
            with os.scandir(path) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=True):
                            listing.append([e.name, 1, 0])
                        else:
                            try:
                                sz = e.stat().st_size
                            except OSError:
                                sz = 0
                            listing.append([e.name, 0, sz])
                    except OSError:
                        continue
        except OSError:
            return result
        listing.sort(key=lambda x: x[0])
        dcache[path] = [mt, listing]
        dirty[0] = True
    seen.add(path)
    folders, files, size_of = [], [], {}
    for name, is_dir_flag, sz in listing:
        if name in exclude:
            continue
        if is_dir_flag:
            if UUID_RE.match(name):
                continue
            folders.append(name)
        else:
            if name.endswith('.jsonl') or name in exclude_files:
                continue
            files.append(name)
            size_of[name] = sz
    for item in folders:
        full = path + '/' + item
        # 価値ある深い枝(projects/memory)だけ深く辿る
        child_max = depth + 6 if (max_depth > 0 and item in ('projects', 'memory')) else max_depth
        result.append({
            'name': item,
            'path': full.replace('/', '\\'),
            'children': scan_directory(full, exclude, child_max, depth + 1, exclude_files, dcache, seen, dirty),
        })
    for item in files:
        full = path + '/' + item
        result.append({'name': item, 'path': full.replace('/', '\\'), 'size': size_of.get(item, 0)})
    return result


@app.route('/api/file_tree')
def file_tree():
    config = load_config()
    if config is None:
        return Response(json.dumps({'error': 'api/config.json がありません。api/config.example.json をコピーして作成してください'},
                                   ensure_ascii=False), mimetype='application/json')
    if request.args.get('root') != '1':
        return Response(json.dumps({'error': 'use root=1'}), mimetype='application/json')
    fresh = request.args.get('fresh') == '1'
    if not fresh and os.path.isfile(TREE_CACHE) and time.time() - os.path.getmtime(TREE_CACHE) < 300:
        with open(TREE_CACHE, encoding='utf-8') as f:
            body = f.read()
        return Response(body, mimetype='application/json',
                        headers={'X-Cache': 'HIT', 'Cache-Control': 'no-store'})
    root = config['root']
    exclude = config.get('excludeFolders', ['.git', 'node_modules'])
    max_depth = int(config.get('maxDepth', 6))
    dcache, seen, dirty = {}, set(), [False]
    if os.path.isfile(DIR_CACHE_FILE):
        try:
            with open(DIR_CACHE_FILE, encoding='utf-8') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                dcache = loaded
        except (OSError, ValueError):
            pass
    tree = {
        'name': os.path.basename(root.rstrip('/')),
        'path': root.replace('/', '\\'),
        'children': scan_directory(root.rstrip('/'), exclude, max_depth, 0, (), dcache, seen, dirty),
    }
    for er in load_roots():
        if 'path' not in er or not os.path.isdir(er['path']):
            continue
        node = {
            'name': er.get('name', os.path.basename(er['path'])),
            'path': er['path'].replace('/', '\\'),
            'children': scan_directory(er['path'].rstrip('/'), er.get('exclude', []),
                                       int(er.get('maxDepth', 4)), 0,
                                       er.get('excludeFiles', []), dcache, seen, dirty),
        }
        if er.get('addedBy') == 'viewer':
            node['added'] = True   # パス欄から足したもの。画面は右クリックに「閲覧範囲から外す」を出す
        tree['children'].append(node)
    # 台帳の保存（今回見に行かなかったフォルダ＝消えた分は落とす）
    if dirty[0] or len(dcache) != len(seen):
        try:
            with open(DIR_CACHE_FILE, 'w', encoding='utf-8') as f:
                json.dump({k: v for k, v in dcache.items() if k in seen}, f)
        except OSError:
            pass
    body = json.dumps(tree, ensure_ascii=False)
    try:
        with open(TREE_CACHE, 'w', encoding='utf-8') as f:
            f.write(body)
    except OSError:
        pass
    return Response(body, mimetype='application/json',
                    headers={'X-Cache': 'MISS', 'Cache-Control': 'no-store'})

# ---------------------------------------------------------------- ファイル配信

CONTENT_TYPES = {
    'html': 'text/html; charset=utf-8', 'htm': 'text/html; charset=utf-8',
    'css': 'text/css; charset=utf-8', 'js': 'text/javascript; charset=utf-8',
    'json': 'application/json; charset=utf-8', 'svg': 'image/svg+xml',
    'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
    'gif': 'image/gif', 'webp': 'image/webp', 'bmp': 'image/bmp', 'ico': 'image/x-icon',
    'pdf': 'application/pdf',
}


@app.route('/serve')
def serve_file():
    config = load_config()
    if config is None:
        return Response('config not found (copy api/config.example.json to api/config.json)', status=500)
    roots = allowed_roots(config)
    p = request.args.get('p', '')
    if not p:
        return Response('no path', status=400)
    if not under_allowed(norm(p), roots):
        return Response('forbidden (outside allowed roots)', status=403)
    real = os.path.realpath(p)
    if not os.path.exists(real):
        return Response('not found', status=404)
    if not os.path.isfile(real):
        return Response('not a file', status=404)
    real_n = norm(real)
    if not any(real_n.startswith(ar + '/') for ar in roots):
        return Response('forbidden (resolved outside allowed roots)', status=403)
    base = real_n.rsplit('/', 1)[-1]
    if base in config.get('denyFiles', []):
        return Response('forbidden (protected file)', status=403)
    ext = os.path.splitext(real)[1].lstrip('.').lower()
    ct = CONTENT_TYPES.get(ext, 'text/plain; charset=utf-8')
    with open(real, 'rb') as f:
        body = f.read()
    return Response(body, mimetype=ct.split(';')[0],
                    headers={'Content-Type': ct, 'Cache-Control': 'no-store',
                             'X-Content-Type-Options': 'nosniff'})


@app.route('/api/stat')
def stat_file():
    """開いているファイルの更新時刻と大きさだけを返す（2026-10-24 追加）。

    画面が数秒ごとに呼び、変わったときだけ本文を読み直すために使う。中身は返さない。
    許可範囲の決まりは serve と同じ。
    """
    config = load_config()
    if config is None:
        return Response('config not found', status=500, mimetype='text/plain')
    roots = allowed_roots(config)
    p = request.args.get('p', '')
    if not p:
        return Response('no path', status=400, mimetype='text/plain')
    if not under_allowed(norm(p), roots):
        return Response('forbidden (outside allowed roots)', status=403, mimetype='text/plain')
    real = os.path.realpath(p)
    if not os.path.isfile(real):
        return Response('not found', status=404, mimetype='text/plain')
    if not any(norm(real).startswith(ar + '/') for ar in roots):
        return Response('forbidden (resolved outside allowed roots)', status=403, mimetype='text/plain')
    st = os.stat(real)
    return Response(json.dumps({'mtime': st.st_mtime, 'size': st.st_size}),
                    mimetype='application/json', headers={'Cache-Control': 'no-store'})

def bookmark_map_ok(config, p):
    """ブックマークの地図を書く場所（config.json の bookmarkMapFile）として、使えるか（2026-11-15 追加）。

    作業フォルダの中の、実在するフォルダの中の .mm だけを通す（newfile と save が受ける場所と、同じ決まり）。
    """
    root_n = norm(config['root'])
    parent, name = os.path.split(p)
    if len(name) <= 3 or len(name) > 200 or not name.lower().endswith('.mm') or any(ch in BAD_NAME_CHARS for ch in name):
        return False
    if not norm(p).startswith(root_n + '/') or not os.path.isdir(parent) or os.path.isdir(p):
        return False
    real_n = norm(os.path.realpath(parent))   # リンクや .. で外へ抜ける場所は、通さない
    return real_n == root_n or real_n.startswith(root_n + '/')


@app.route('/api/settings')
def settings():
    """画面が起動のときに読む設定（2026-11-15 追加）。次の2つを返す。

    mmEditor         マインドマップ（.mm）を開く編集画面のページ（HTML）の絶対パス。
                     閲覧範囲の中にある、実在するファイルのときだけ返す（serve が配れるページだけを、画面に教える）。
    bookmarkMapFile  ブックマークの帯の 🧠 ボタンが、ブックマークの地図を書く .mm の絶対パス（2026-11-15 追加）。
                     作業フォルダの中の、実在するフォルダの中の .mm のときだけ返す（bookmark_map_ok）。
    """
    out = {}
    config = load_config()
    p = config.get('mmEditor') if config else None
    if isinstance(p, str) and p:
        roots = allowed_roots(config)
        real = os.path.realpath(p)
        if under_allowed(norm(p), roots) and os.path.isfile(real) and any(norm(real).startswith(ar + '/') for ar in roots):
            out['mmEditor'] = p.replace('/', '\\')
    p = config.get('bookmarkMapFile') if config else None
    if isinstance(p, str) and p and bookmark_map_ok(config, p):
        out['bookmarkMapFile'] = p.replace('/', '\\')
    return Response(json.dumps(out, ensure_ascii=False), mimetype='application/json', headers={'Cache-Control': 'no-store'})

# ---------------------------------------------------------------- 保存

SAVE_EXTS = {'md', 'txt', 'json', 'py', 'php', 'js', 'css', 'html', 'htm', 'xml', 'csv',
             'yml', 'yaml', 'sql', 'sh', 'bat', 'puml', 'ini', 'env', 'gitignore',
             'mm'}   # FreeMind のマインドマップ（2026-11-15 追加。マインドマップの編集画面が、同じ .mm に書き戻すため）


# 本文をそのまま受け取る形（下の save_file の 2）で、受け取る本文の上限
SAVE_RAW_MAX = 64 * 1024 * 1024
# 控えの写しの場所の長さの上限。超えるときは、短い形の名前にする（Windows の決まりの 260 字より短くしておく）
BACKUP_PATH_MAX = 240


def file_sig(path, data):
    """ファイルの中身の SHA-256 と、更新時刻と、大きさ（更新時刻と大きさは、api/stat と同じ値）。"""
    st = os.stat(path)
    return {'sha256': hashlib.sha256(data).hexdigest(), 'mtime': st.st_mtime, 'size': st.st_size}


def backup_target(config, real):
    """控えの写しを置く場所を返す。置かないときは None（2026-11-15 追加）。

    設定（config.json の backupDir）に、控えのフォルダの絶対パスを書く。作業フォルダの中のフォルダだけを受ける。
    形は <backupDir>/<作業フォルダからの相対の場所>/<名前>_<YYYYMMDD><拡張子>。その日の最初の1回だけ作るので、名前は日付までにする。
    場所が長すぎるときは、<backupDir>/<名前>_<YYYYMMDD>_<元の場所の SHA-256 の頭の8字><拡張子> にする。
    控えのフォルダの中のファイルは、控えを作らない。
    """
    bdir = config.get('backupDir')
    if not isinstance(bdir, str) or not bdir.strip():
        return None
    root_real = os.path.realpath(config['root'])
    b_real = os.path.realpath(bdir)
    if not norm(b_real).startswith(norm(root_real) + '/'):
        return None
    if norm(real).startswith(norm(b_real) + '/'):
        return None
    stem, ext = os.path.splitext(os.path.basename(real))
    day = time.strftime('%Y%m%d')
    target = os.path.normpath(os.path.join(b_real, os.path.relpath(os.path.dirname(real), root_real), '%s_%s%s' % (stem, day, ext)))
    if len(target) > BACKUP_PATH_MAX:
        mark = hashlib.sha256(norm(real).encode('utf-8')).hexdigest()[:8]
        target = os.path.join(b_real, '%s_%s_%s%s' % (stem[:60], day, mark, ext))
    return target


@app.route('/save', methods=['POST'])
@viewer_only
def save_file():
    """ファイルを書き換える窓口。本文の渡し方は2つ。

    1. フォーム（p と body）。画面の「編集」が使う。答えは字（OK: … / NG: …）。
    2. 本文をそのまま（Content-Type: application/octet-stream。場所は URL の p）。受け取ったバイトを、そのまま書く（2026-11-15 追加）。
       本文の枠のページ（マインドマップの編集画面など）が、表示中のファイルを書き戻すために使う。答えは JSON。
       URL に、次の3つを付けられる。
         base=<SHA-256>  いまのファイルの中身の SHA-256 が、これと違えば、書かずに 409 を返す（ほかの道具が、先に書き換えたとき）
         backup=1        書く前に、その日の最初の1回だけ、いまのファイルの写しを、控えのフォルダ（backup_target）に作る
         dry=1           書かずに、書けるかどうかと、いまのファイルの SHA-256 を返す

    どちらの形でも、.. やリンクをたどった先が作業フォルダの外なら、断る（rename、mkdir、newfile と同じ守り）。
    """
    raw = request.mimetype == 'application/octet-stream'
    src = request.args if raw else request.form

    def ng(msg, status, **more):
        if raw:
            return Response(json.dumps(dict({'ok': False, 'error': msg}, **more), ensure_ascii=False),
                            status=status, mimetype='application/json', headers={'Cache-Control': 'no-store'})
        return Response('NG: ' + msg, status=status, mimetype='text/plain')

    config = load_config()
    if config is None:
        return ng('config not found', 500)
    root_n = norm(config['root'])
    p = src.get('p', '')
    if not p:
        return ng('no path', 400)
    if not norm(p).startswith(root_n + '/'):
        return ng('outside root', 403)
    ext = os.path.splitext(p)[1].lstrip('.').lower()
    if ext not in SAVE_EXTS:
        return ng('not editable type (.' + ext + ')', 415)
    if not os.path.isfile(p):
        return ng('file not found', 404)
    # .. やリンクで、作業フォルダの外へ抜ける手口を塞ぐ（2026-11-15 追加。これまでは、.. を入れた場所で、外のファイルに書けた）
    real = os.path.realpath(p)
    if not norm(real).startswith(norm(os.path.realpath(config['root'])) + '/'):
        return ng('outside root (resolved)', 403)
    if not raw:
        body = request.form.get('body', '').encode('utf-8')
        try:
            with open(p, 'wb') as f:
                f.write(body)
        except OSError:
            return ng('write failed', 500)
        return Response('OK: %d bytes saved' % len(body), mimetype='text/plain')

    # ---- 本文をそのまま受け取る形 ----
    if request.content_length is not None and request.content_length > SAVE_RAW_MAX:
        return ng('too large', 413)
    try:
        with open(real, 'rb') as f:
            cur = f.read()
    except OSError:
        return ng('read failed', 500)
    sig = file_sig(real, cur)
    base = request.args.get('base', '').strip().lower()
    if base and base != sig['sha256']:
        return ng('changed', 409, **sig)
    target = backup_target(config, real)
    if request.args.get('dry') == '1':
        return Response(json.dumps(dict(sig, ok=True, dry=True, backupDir=target is not None)),
                        mimetype='application/json', headers={'Cache-Control': 'no-store'})
    body = request.get_data(cache=False)
    made = False
    if request.args.get('backup') == '1' and target is not None and not os.path.exists(target):
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, 'xb') as f:   # x は既にあれば失敗する（控えを上書きしない）
                f.write(cur)
            made = True
        except OSError:
            return ng('backup failed', 500)
    try:
        with open(real, 'wb') as f:
            f.write(body)
        with open(real, 'rb') as f:
            now = f.read()
    except OSError:
        return ng('write failed', 500)
    out = file_sig(real, now)
    if now != body:   # 書いた中身を読み戻して、受け取った本文と同じかを確かめる
        return ng('write not verified', 500, **out)
    has = target is not None and os.path.isfile(target)
    out.update(ok=True, bytes=len(body), backup=target if has else '', backupMade=made, backupDir=target is not None)
    return Response(json.dumps(out, ensure_ascii=False), mimetype='application/json', headers={'Cache-Control': 'no-store'})

# ---------------------------------------------------------------- フォルダ作成

# 名前に使えない文字（区切り・Windowsで禁止の記号）。作る場所をずらさせない
BAD_NAME_CHARS = set('\\/:*?"<>|')


@app.route('/mkdir', methods=['POST'])
@viewer_only
def make_dir():
    """右クリックメニューの「ここにフォルダを作る」の窓口（2026-09-20 追加）。

    安全の決まり:
    作業フォルダの中だけ・1階層だけ・既にある名前は断る・削除はしない。
    """
    config = load_config()
    if config is None:
        return Response('NG: config not found', status=500, mimetype='text/plain')
    root_n = norm(config['root'])
    p = request.form.get('p', '')
    name = request.form.get('name', '').strip()
    if not p or not name:
        return Response('NG: 親フォルダと名前が要ります', status=400, mimetype='text/plain')
    if any(ch in BAD_NAME_CHARS for ch in name) or name in ('.', '..') or len(name) > 200:
        return Response('NG: フォルダ名に使えない文字が入っています', status=400, mimetype='text/plain')
    p_n = norm(p)
    if p_n != root_n and not p_n.startswith(root_n + '/'):
        return Response('NG: 作業フォルダの外には作れません', status=403, mimetype='text/plain')
    if not os.path.isdir(p):
        return Response('NG: 親フォルダがありません', status=404, mimetype='text/plain')
    real_n = norm(os.path.realpath(p))   # リンクや .. で外へ抜ける手口を塞ぐ
    if real_n != root_n and not real_n.startswith(root_n + '/'):
        return Response('NG: 作業フォルダの外には作れません（実体）', status=403, mimetype='text/plain')
    target = os.path.join(p, name)
    if os.path.exists(target):
        return Response('NG: 同じ名前のものが既にあります', status=409, mimetype='text/plain')
    try:
        os.mkdir(target)   # 再帰にしない（深い階層を一気に作らせない）
    except OSError as e:
        return Response('NG: 作成に失敗しました（%s）' % e, status=500, mimetype='text/plain')
    return Response('OK: フォルダを作りました: ' + name, mimetype='text/plain')

@app.route('/newfile', methods=['POST'])
@viewer_only
def make_file():
    """右クリックメニューの「ここにファイルを作る」の窓口（2026-09-27 追加）。

    安全の決まり:
    作業フォルダの中だけ・既にある名前は断る・中身は空・削除はしない。
    """
    config = load_config()
    if config is None:
        return Response('NG: config not found', status=500, mimetype='text/plain')
    root_n = norm(config['root'])
    p = request.form.get('p', '')
    name = request.form.get('name', '').strip()
    if not p or not name:
        return Response('NG: 親フォルダと名前が要ります', status=400, mimetype='text/plain')
    if any(ch in BAD_NAME_CHARS for ch in name) or name in ('.', '..') or len(name) > 200:
        return Response('NG: 名前に使えない文字が入っています', status=400, mimetype='text/plain')
    p_n = norm(p)
    if p_n != root_n and not p_n.startswith(root_n + '/'):
        return Response('NG: 作業フォルダの外には作れません', status=403, mimetype='text/plain')
    if not os.path.isdir(p):
        return Response('NG: 親フォルダがありません', status=404, mimetype='text/plain')
    real_n = norm(os.path.realpath(p))
    if real_n != root_n and not real_n.startswith(root_n + '/'):
        return Response('NG: 作業フォルダの外には作れません（実体）', status=403, mimetype='text/plain')
    target = os.path.join(p, name)
    if os.path.exists(target):
        return Response('NG: 同じ名前のものが既にあります', status=409, mimetype='text/plain')
    try:
        with open(target, 'x', encoding='utf-8'):   # x は既にあれば失敗する（上書きしない）
            pass
    except OSError as e:
        return Response('NG: 作成に失敗しました（%s）' % e, status=500, mimetype='text/plain')
    return Response('OK: ファイルを作りました: ' + name, mimetype='text/plain')


@app.route('/rename', methods=['POST'])
@viewer_only
def rename_path():
    """右クリックメニューの「名前を変える」の窓口（2026-09-27 追加）。

    安全の決まり:
    作業フォルダの中だけ・同じ場所のまま名前だけ変える・既にある名前は断る・削除はしない。
    """
    config = load_config()
    if config is None:
        return Response('NG: config not found', status=500, mimetype='text/plain')
    root_n = norm(config['root'])
    p = request.form.get('p', '')
    name = request.form.get('name', '').strip()
    if not p or not name:
        return Response('NG: 対象と新しい名前が要ります', status=400, mimetype='text/plain')
    if any(ch in BAD_NAME_CHARS for ch in name) or name in ('.', '..') or len(name) > 200:
        return Response('NG: 名前に使えない文字が入っています', status=400, mimetype='text/plain')
    p_n = norm(p)
    if p_n == root_n:
        return Response('NG: 作業フォルダ自体の名前は変えられません', status=403, mimetype='text/plain')
    if not p_n.startswith(root_n + '/'):
        return Response('NG: 作業フォルダの外のものは変えられません', status=403, mimetype='text/plain')
    if not os.path.exists(p):
        return Response('NG: そのファイル・フォルダがありません', status=404, mimetype='text/plain')
    real_n = norm(os.path.realpath(p))
    if not real_n.startswith(root_n + '/'):
        return Response('NG: 作業フォルダの外のものは変えられません（実体）', status=403, mimetype='text/plain')
    target = os.path.join(os.path.dirname(p), name)
    if norm(target) != p_n and os.path.exists(target):
        return Response('NG: 同じ名前のものが既にあります', status=409, mimetype='text/plain')
    try:
        os.rename(p, target)
    except OSError as e:
        return Response('NG: 名前を変えられませんでした（%s）' % e, status=500, mimetype='text/plain')
    return Response('OK: 名前を変えました: ' + name, mimetype='text/plain')


# ---------------------------------------------------------------- git 差分（読み取り専用）

def run_git(args, cwd=None):
    try:
        out = subprocess.run(['git', '-c', 'core.quotepath=false'] + args, cwd=cwd,
                             capture_output=True, timeout=60, creationflags=NO_WINDOW)
        return (out.stdout + out.stderr).decode('utf-8', 'replace')
    except Exception as e:  # git不在等
        return 'fatal: ' + str(e)


@app.route('/git_diff')
def git_diff():
    config = load_config()
    if config is None:
        return Response('config not found', status=500, mimetype='text/plain')
    roots = allowed_roots(config)
    p = request.args.get('p', '')
    if not p:
        return Response('no path', status=400, mimetype='text/plain')
    is_file = os.path.isfile(p)
    if not is_file and not os.path.isdir(p):
        return Response('not found', status=404, mimetype='text/plain')
    real = os.path.realpath(p)
    if not under_allowed(norm(p), roots) or not under_allowed(norm(real), roots):
        return Response('forbidden (outside allowed roots)', status=403, mimetype='text/plain')
    repo_dir = os.path.dirname(real) if is_file else real
    top = run_git(['-C', repo_dir, 'rev-parse', '--show-toplevel']).strip()
    if not top or 'fatal' in top.lower() or 'not a git' in top.lower():
        return Response('not a git repository: ' + p, status=404, mimetype='text/plain')
    top_n = norm(top)
    if not under_allowed(top_n, roots):
        return Response('forbidden (repo root outside allowed roots)', status=403, mimetype='text/plain')
    real_fwd = real.replace('\\', '/')
    pathspec, rel_label = [], ''
    if (real_fwd.lower() + '/').startswith(top_n + '/') and real_fwd.lower() != top_n:
        rel_label = real_fwd[len(top_n) + 1:]
        pathspec = ['--', rel_label]
    status = run_git(['-C', top, 'status', '--short'] + pathspec)
    unstaged = run_git(['-C', top, 'diff'] + pathspec)
    staged = run_git(['-C', top, 'diff', '--cached'] + pathspec)
    if is_file and not unstaged.strip() and not staged.strip() and status.lstrip().startswith('??'):
        ni = run_git(['diff', '--no-index', '--', os.devnull, real])
        if ni.strip():
            unstaged = '# 未追跡の新規ファイル（全行が追加扱い）\n' + ni
        else:
            unstaged = '# 未追跡の新規ファイルです（内容はファイルを開いて確認）\n'
    out = '# リポジトリ: %s\n' % top
    if rel_label:
        out += '# 対象を絞り込み: %s\n' % rel_label
    out += '# 取得時刻: %s\n' % time.strftime('%Y-%m-%d %H:%M:%S')
    out += '#\n# ==== 変更ファイル一覧 (git status --short) ====\n'
    out += status if status else '# （変更なし・作業ツリーはクリーン）\n'
    out += '\n# ==== 未ステージの差分 (git diff) ====\n'
    out += unstaged if unstaged else '# （なし）\n'
    out += '\n# ==== ステージ済みの差分 (git diff --cached) ====\n'
    out += staged if staged else '# （なし）\n'
    return Response(out, mimetype='text/plain', headers={'Cache-Control': 'no-store'})

# ---------------------------------------------------------------- git ステータス（ツリー色つけ）

GS_CACHE = os.path.join(tempfile.gettempdir(), 'hhscope_py_gitstatus_cache.json')
GS_LOCK = os.path.join(tempfile.gettempdir(), 'hhscope_py_gitstatus_lock')


def find_repos(d, exclude, depth):
    if depth < 0:
        return []
    if os.path.isdir(d + '/.git'):
        return [d]
    repos = []
    try:
        items = os.listdir(d)
    except OSError:
        return repos
    for it in items:
        if it in ('.', '..') or it in exclude:
            continue
        full = d + '/' + it
        if os.path.isdir(full):
            repos.extend(find_repos(full, exclude, depth - 1))
    return repos


@app.route('/git_status')
def git_status():
    if os.path.isfile(GS_CACHE) and time.time() - os.path.getmtime(GS_CACHE) < 90:
        with open(GS_CACHE, encoding='utf-8') as f:
            return Response(f.read(), mimetype='application/json',
                            headers={'X-Cache': 'HIT', 'Cache-Control': 'no-store'})
    if os.path.isfile(GS_LOCK) and time.time() - os.path.getmtime(GS_LOCK) < 60:
        body = '{"repos": 0, "files": {}}'
        if os.path.isfile(GS_CACHE):
            with open(GS_CACHE, encoding='utf-8') as f:
                body = f.read()
        return Response(body, mimetype='application/json', headers={'X-Cache': 'BUSY'})
    try:
        with open(GS_LOCK, 'w') as f:
            f.write('1')
    except OSError:
        pass
    config = load_config()
    if config is None:
        return Response('{"error": "config not found"}', mimetype='application/json')
    exclude = config.get('excludeFolders', [])
    bases = [config['root'].replace('\\', '/')]
    for er in load_roots():
        if 'path' in er and os.path.isdir(er['path']):
            bases.append(er['path'].replace('\\', '/'))
    repos = []
    for b in bases:
        repos.extend(find_repos(b.rstrip('/'), exclude, 4))
    files = {}
    for repo in repos:
        out = run_git(['-C', repo, 'status', '--porcelain', '-uall'])
        if not out or out.lower().startswith('fatal'):
            continue
        for line in out.split('\n'):
            if len(line) < 4:
                continue
            xy, path = line[:2], line[3:].strip()
            if ' -> ' in path:
                path = path.split(' -> ', 1)[1]
            path = path.strip('"')
            abs_p = (repo + '/' + path).replace('/', '\\')
            files[abs_p] = 'new' if ('?' in xy or 'A' in xy) else 'mod'
    body = json.dumps({'repos': len(repos), 'files': files}, ensure_ascii=False)
    try:
        with open(GS_CACHE, 'w', encoding='utf-8') as f:
            f.write(body)
    except OSError:
        pass
    return Response(body, mimetype='application/json',
                    headers={'X-Cache': 'MISS', 'Cache-Control': 'no-store'})

# ---------------------------------------------------------------- 全文検索（索引方式）

FTS_EXTS = {'md', 'html', 'htm'}
FTS_MAX_SIZE = 2 * 1024 * 1024
FTS_PACK = os.path.join(tempfile.gettempdir(), 'hhscope_py_fts.pack')
FTS_MANIFEST = os.path.join(tempfile.gettempdir(), 'hhscope_py_fts_manifest.json')


def fts_bases_exclude(config):
    exclude = list(config.get('excludeFolders', []))
    exclude += config.get('ftsExcludeFolders', [])  # 機密フォルダは索引に絶対入れない
    bases = [config['root'].replace('\\', '/')]
    for er in load_roots():
        if 'path' in er and os.path.isdir(er['path']):
            bases.append(er['path'].replace('\\', '/'))
    return bases, exclude, config.get('denyFiles', [])


def fts_walk(bases, exclude, deny_files):
    cur = {}
    stack = [b.rstrip('/') for b in bases]
    while stack:
        d = stack.pop()
        try:
            items = os.listdir(d)
        except OSError:
            continue
        for it in items:
            if it in exclude:
                continue
            full = d + '/' + it
            if os.path.isdir(full):
                if not UUID_RE.match(it):
                    stack.append(full)
                continue
            if it in deny_files:
                continue
            ext = it.rsplit('.', 1)[-1].lower() if '.' in it else ''
            if ext not in FTS_EXTS:
                continue
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_size > FTS_MAX_SIZE or st.st_size == 0:
                continue
            cur[full] = [int(st.st_mtime), st.st_size]
    return cur


def fts_load_manifest():
    if not os.path.isfile(FTS_MANIFEST):
        return {'entries': {}, 'garbage': 0, 'pending': {}}
    try:
        with open(FTS_MANIFEST, encoding='utf-8') as f:
            m = json.load(f)
    except (OSError, ValueError):
        return {'entries': {}, 'garbage': 0, 'pending': {}}
    if not isinstance(m, dict) or 'entries' not in m:
        return {'entries': {}, 'garbage': 0, 'pending': {}}
    m.setdefault('pending', {})
    return m


def fts_save_manifest(m):
    with open(FTS_MANIFEST, 'w', encoding='utf-8') as f:
        json.dump(m, f)


@app.route('/api/fts')
def fts():
    config = load_config()
    if config is None:
        return Response('{"error": "config not found"}', mimetype='application/json')
    op = request.args.get('op', '')
    if op == 'build':
        man = fts_load_manifest()
        if not man['pending']:
            bases, exclude, deny = fts_bases_exclude(config)
            cur = fts_walk(bases, exclude, deny)
            for path, ms in cur.items():
                e = man['entries'].get(path)
                if e is None or e['mtime'] != ms[0] or e['size'] != ms[1]:
                    man['pending'][path] = ms
            for path in list(man['entries']):
                if path not in cur:
                    man['garbage'] += man['entries'][path]['len']
                    del man['entries'][path]
        deadline = time.time() + 12.0
        done = 0
        with open(FTS_PACK, 'ab') as fh:
            fh.seek(0, os.SEEK_END)
            for path in list(man['pending']):
                if time.time() > deadline:
                    break
                ms = man['pending'].pop(path)
                done += 1
                try:
                    with open(path, 'rb') as src:
                        body = src.read()
                except OSError:
                    continue
                if path in man['entries']:
                    man['garbage'] += man['entries'][path]['len']
                off = fh.tell()
                fh.write(body)
                man['entries'][path] = {'off': off, 'len': len(body), 'mtime': ms[0], 'size': ms[1]}
        remaining = len(man['pending'])
        if remaining == 0 and man['garbage'] > 0:
            pack_size = os.path.getsize(FTS_PACK) if os.path.isfile(FTS_PACK) else 0
            if man['garbage'] > pack_size / 2:
                tmp = FTS_PACK + '.new'
                with open(FTS_PACK, 'rb') as src, open(tmp, 'wb') as dst:
                    for path, e in man['entries'].items():
                        src.seek(e['off'])
                        body = src.read(max(e['len'], 1))
                        e['off'] = dst.tell()
                        dst.write(body)
                os.replace(tmp, FTS_PACK)  # 索引ファイル自身の入れ替え（ワークスペースのファイルではない）
                man['garbage'] = 0
        fts_save_manifest(man)
        return Response(json.dumps({'op': 'build', 'processed': done, 'remaining': remaining,
                                    'indexed': len(man['entries'])}), mimetype='application/json')
    if op == 'search':
        q = request.args.get('q', '').strip()
        if len(q) < 2:
            return Response(json.dumps({'error': '検索語は2文字以上'}, ensure_ascii=False),
                            mimetype='application/json')
        terms = [t.encode('utf-8') for t in q.split()]
        man = fts_load_manifest()
        if not man['entries'] or not os.path.isfile(FTS_PACK):
            return Response(json.dumps({'need_build': True, 'reason': '索引が未作成'}, ensure_ascii=False),
                            mimetype='application/json')
        changed = list(man['pending'])
        if len(changed) > 800:
            return Response(json.dumps({'need_build': True,
                                        'reason': '未反映の変更が%d件' % len(changed)}, ensure_ascii=False),
                            mimetype='application/json')
        changed_set = set(changed)
        hits, truncated, max_files = [], False, 200

        def probe(body, path):
            low = body.lower()
            for t in terms:
                if t.lower() not in low:
                    return
            pos = low.index(terms[0].lower())
            line_no = body.count(b'\n', 0, pos) + 1
            ls = body.rfind(b'\n', 0, pos) + 1
            le = body.find(b'\n', pos)
            if le < 0:
                le = len(body)
            line = body[ls:le].decode('utf-8', 'replace').strip()
            if len(line) > 160:
                line = line[:160] + '…'
            hits.append({'path': path.replace('/', '\\'), 'line': line_no, 'text': line})

        with open(FTS_PACK, 'rb') as fh:
            for path, e in man['entries'].items():
                if len(hits) >= max_files:
                    truncated = True
                    break
                if path in changed_set:
                    continue
                fh.seek(e['off'])
                probe(fh.read(e['len']) if e['len'] > 0 else b'', path)
        for path in changed:
            if len(hits) >= max_files:
                truncated = True
                break
            try:
                with open(path, 'rb') as f:
                    probe(f.read(), path)
            except OSError:
                pass
        hits.sort(key=lambda h: h['path'])
        return Response(json.dumps({'q': q, 'hits': hits, 'indexed': len(man['entries']),
                                    'live': len(changed), 'truncated': truncated}, ensure_ascii=False),
                        mimetype='application/json')
    return Response(json.dumps({'error': 'op は build か search'}, ensure_ascii=False),
                    mimetype='application/json')

# ---------------------------------------------------------------- PlantUML その場描画

PUML_CACHE_DIR = os.path.join(tempfile.gettempdir(), 'hhscope_py_puml')


@app.route('/api/puml')
def puml():
    config = load_config()
    if config is None:
        return Response('config not found', status=500, mimetype='text/plain')
    jar = os.path.join(BASE_DIR, 'api', 'bin', 'plantuml.jar')
    java = config.get('javaPath', 'java')
    if not os.path.isfile(jar):
        return Response('plantuml.jar not installed', status=501, mimetype='text/plain')
    roots = allowed_roots(config)
    p = request.args.get('p', '')
    if not p or not p.lower().endswith('.puml'):
        return Response('need .puml path', status=400, mimetype='text/plain')
    real = os.path.realpath(p)
    if not os.path.isfile(real):
        return Response('not found', status=404, mimetype='text/plain')
    real_n = norm(real)
    if not any(real_n.startswith(ar + '/') for ar in roots):
        return Response('forbidden', status=403, mimetype='text/plain')
    os.makedirs(PUML_CACHE_DIR, exist_ok=True)
    import hashlib
    key = hashlib.md5(('%s|%d' % (real_n, int(os.path.getmtime(real)))).encode()).hexdigest()
    cache_file = os.path.join(PUML_CACHE_DIR, key + '.svg')
    if os.path.isfile(cache_file):
        with open(cache_file, 'rb') as f:
            return Response(f.read(), mimetype='image/svg+xml', headers={'X-Puml': 'cache'})
    with open(real, 'rb') as f:
        src = f.read()
    try:
        proc = subprocess.run([java, '-Djava.awt.headless=true', '-jar', jar,
                               '-tsvg', '-charset', 'UTF-8', '-pipe'],
                              input=src, capture_output=True, timeout=120, creationflags=NO_WINDOW)
    except Exception as e:
        return Response('java start failed: %s' % e, status=500, mimetype='text/plain')
    svg = proc.stdout
    if b'<svg' not in svg:
        return Response(b'render failed\n' + proc.stderr[:500], status=500, mimetype='text/plain')
    try:
        with open(cache_file, 'wb') as f:
            f.write(svg)
    except OSError:
        pass
    return Response(svg, mimetype='image/svg+xml', headers={'X-Puml': 'fresh'})

# ---------------------------------------------------------------- 棚（左のツリーの一番上の段の分け方）

SHELF_FILE = os.path.join(BASE_DIR, 'api', 'shelves.json')


@app.route('/api/shelves')
def shelves():
    """左のツリーの一番上の段を、意味のまとまり（棚）に分けて見せるための割り当てを返す（2026-12-28 追加）。

    置き場は api/shelves.json（使う人ごとのフォルダ名が入るので git 管理外。見本は api/shelves.example.json）。
    読むだけの窓口で、書き換えはしない。棚の名前と中身を変えるときは、ファイルを直接直す。
    ファイルが無いときは {"exists": false} を返し、画面はこれまでどおりの名前順の並びで出す。
    """
    if not os.path.isfile(SHELF_FILE):
        return Response(json.dumps({'exists': False}), mimetype='application/json', headers={'Cache-Control': 'no-store'})
    try:
        with open(SHELF_FILE, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return Response('NG: shelves.json is broken', status=500, mimetype='text/plain')
    if not isinstance(data, dict) or not isinstance(data.get('zones'), list):
        return Response('NG: shelves.json has no "zones" list', status=500, mimetype='text/plain')
    data['exists'] = True
    return Response(json.dumps(data, ensure_ascii=False), mimetype='application/json', headers={'Cache-Control': 'no-store'})

# ---------------------------------------------------------------- ブックマーク

BM_FILE = os.path.join(BASE_DIR, 'api', 'bookmarks.json')
BM_MAX_ITEMS = 2000


@app.route('/api/bookmarks', methods=['GET', 'POST'])
@viewer_only
def bookmarks():
    """ブックマークの読み書き（2026-10-04 追加）。置き場は api/bookmarks.json（git 管理外）。

    ブラウザの localStorage だけに置くと、ブラウザのデータを消したときに一緒に消えるため、ファイルに置く。
    書けるのはこの1ファイルだけで、中身は {path, name, dir} の並びに限る。
    GET は {"exists": ファイルがあるか, "items": 並び} を返す。ファイルが無いときは画面側が手元の分を書き出す。
    """
    if request.method == 'GET':
        if not os.path.isfile(BM_FILE):
            return Response(json.dumps({'exists': False, 'items': []}), mimetype='application/json')
        try:
            with open(BM_FILE, encoding='utf-8') as f:
                items = json.load(f)
        except (OSError, ValueError):
            return Response('NG: bookmarks.json is broken', status=500, mimetype='text/plain')
        if not isinstance(items, list):
            items = []
        return Response(json.dumps({'exists': True, 'items': items}, ensure_ascii=False),
                        mimetype='application/json')
    try:
        items = json.loads(request.form.get('body', ''))
    except ValueError:
        return Response('NG: not json', status=400, mimetype='text/plain')
    if not isinstance(items, list) or len(items) > BM_MAX_ITEMS:
        return Response('NG: not a list', status=400, mimetype='text/plain')
    clean = []
    for b in items:
        if not isinstance(b, dict) or not isinstance(b.get('path'), str) or not b['path']:
            return Response('NG: bad item', status=400, mimetype='text/plain')
        name = b.get('name')
        clean.append({'path': b['path'], 'name': name if isinstance(name, str) else '', 'dir': bool(b.get('dir'))})
    # 書きかけで落ちても元のファイルが壊れないよう、別名に書いてから差し替える
    tmp = BM_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(clean, f, ensure_ascii=False, indent=4)
        os.replace(tmp, BM_FILE)
    except OSError:
        return Response('NG: write failed', status=500, mimetype='text/plain')
    return Response('OK: %d bookmarks saved' % len(clean), mimetype='text/plain')

# ---------------------------------------------------------------- 閲覧範囲の追加と外す（パス欄・右クリックから）

# パス欄から足すフォルダで、ツリーに出さないもの。キャッシュは数が多く、開いても読めない
# （2026-10-31。Playwright のブラウザの箱は 17,512 ファイルあり、大半がキャッシュだった）
ADD_ROOT_EXCLUDE = ['.git', 'node_modules', '__pycache__', '.venv', 'venv',
                    'Cache', 'Code Cache', 'GPUCache', 'Service Worker', 'GrShaderCache', 'ShaderCache',
                    'GPUPersistentCache', 'DawnCache', 'DawnWebGPUCache', 'DawnGraphiteCache', 'Shared Dictionary']
ADD_ROOT_DEPTH = 4
ADD_ROOT_MAX_ROWS = 5000   # これを超えるフォルダは足さない（下のツリーは全部の行を作るので、重くなる）
ROOTS_LOCK = threading.Lock()   # 2つの依頼が同時に読んで書くと、片方の追加が消えるため


def count_rows(path, exclude, max_depth, limit, depth=0):
    """ツリーに出る行の数を、scan_directory と同じ決まりで数える。limit を超えたら、そこで数えるのをやめる。"""
    if max_depth > 0 and depth >= max_depth:
        return 0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return 0
    n = 0
    for e in entries:
        if e.name in exclude:
            continue
        try:
            is_dir = e.is_dir(follow_symlinks=True)
        except OSError:
            continue
        if is_dir:
            if UUID_RE.match(e.name):
                continue
            n += 1
            child_max = depth + 6 if (max_depth > 0 and e.name in ('projects', 'memory')) else max_depth
            n += count_rows(e.path, exclude, child_max, limit - n, depth + 1)
        elif not e.name.endswith('.jsonl'):
            n += 1
        if n > limit:
            break
    return n


def save_roots(items):
    """api/roots.json を書き直す。手でも読めるよう、1つの設定を1行ずつにし、並びは1行にまとめる。
    書きかけで落ちても元のファイルが壊れないよう、別名に書いてから差し替える（ブックマークと同じ）。"""
    lines = ['[']
    for i, er in enumerate(items):
        keys = list(er.keys())
        lines.append('  {')
        for j, k in enumerate(keys):
            lines.append('    %s: %s%s' % (json.dumps(k, ensure_ascii=False), json.dumps(er[k], ensure_ascii=False),
                                         ',' if j < len(keys) - 1 else ''))
        lines.append('  }' + (',' if i < len(items) - 1 else ''))
    lines.append(']')
    tmp = ROOTS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')
    os.replace(tmp, ROOTS_FILE)


@app.route('/api/add_root', methods=['POST'])
@viewer_only
def add_root():
    """パス欄の「閲覧範囲に追加」の窓口（2026-10-31 追加）。api/roots.json に1つ足す。

    安全の決まり:
    読み取り専用で見られるようにするだけ（保存できるのは作業フォルダの中のまま）・ドライブの直下は断る・
    すでに閲覧範囲の中にあるもの、閲覧範囲を中に含むものは断る・ツリーに出る行が 5,000 を超えるものは断る。
    ファイルのパスなら、そのファイルが入っているフォルダを足す。
    """
    config = load_config()
    if config is None:
        return Response('NG: config not found', status=500, mimetype='text/plain')
    p = request.form.get('p', '').strip().strip('"')
    if not p or not os.path.isabs(p):
        return Response('NG: 絶対パスを入れてください', status=400, mimetype='text/plain')
    if not os.path.exists(p):
        return Response('NG: そのファイル・フォルダがありません', status=404, mimetype='text/plain')
    is_file = os.path.isfile(p)
    folder = os.path.realpath(os.path.dirname(p) if is_file else p)
    if os.path.dirname(folder) == folder:
        return Response('NG: ドライブの直下は追加しません', status=400, mimetype='text/plain')
    folder_n = norm(folder)
    with ROOTS_LOCK:
        try:
            items = load_roots()
            roots = allowed_roots(config)
        except (OSError, ValueError):
            return Response('NG: api/roots.json が壊れています', status=500, mimetype='text/plain')
        if under_allowed(folder_n, roots):
            return Response('NG: すでに閲覧範囲の中です（ツリーに無いときは、除外の決まりで出していません）',
                            status=409, mimetype='text/plain')
        # フォルダが一時的に無くて閲覧範囲から抜けている設定も、同じものを二重に足さない
        if any(isinstance(er, dict) and norm(str(er.get('path', ''))) == folder_n for er in items):
            return Response('NG: すでに api/roots.json に書いてあります', status=409, mimetype='text/plain')
        if any(ar.startswith(folder_n + '/') for ar in roots):
            return Response('NG: 閲覧範囲のフォルダを中に含むため追加しません', status=409, mimetype='text/plain')
        if count_rows(folder, ADD_ROOT_EXCLUDE, ADD_ROOT_DEPTH, ADD_ROOT_MAX_ROWS) > ADD_ROOT_MAX_ROWS:
            return Response('NG: ツリーに出る行が %s を超えるため追加しません（もっと下のフォルダを指定してください）'
                            % format(ADD_ROOT_MAX_ROWS, ','), status=400, mimetype='text/plain')
        # 名前は「フォルダ名（1つ上のフォルダ名）」。手で書いた設定（.claude（Claude設定）など）と同じ形にそろえる
        parent = os.path.basename(os.path.dirname(folder))
        name = os.path.basename(folder) + ('（%s）' % parent if parent else '')
        items.append({'name': name, 'path': folder.replace('\\', '/'), 'maxDepth': ADD_ROOT_DEPTH,
                      'exclude': ADD_ROOT_EXCLUDE, 'excludeFiles': [], 'addedBy': 'viewer'})
        try:
            save_roots(items)
        except OSError:
            return Response('NG: api/roots.json に書けませんでした', status=500, mimetype='text/plain')
    return Response(json.dumps({'path': folder, 'name': name, 'file': is_file}, ensure_ascii=False),
                    mimetype='application/json')


@app.route('/api/remove_root', methods=['POST'])
@viewer_only
def remove_root():
    """ツリーの右クリックの「閲覧範囲から外す」の窓口（2026-10-31 追加）。

    外せるのは、パス欄から足したもの（addedBy が viewer）だけ。手で書いた設定（.claude など）は、
    除外するフォルダを手で選んであり、外すと元に戻せないため、ここでは外さない。フォルダの中身には触らない。
    """
    p = request.form.get('p', '').strip()
    if not p:
        return Response('NG: no path', status=400, mimetype='text/plain')
    key = norm(p)
    with ROOTS_LOCK:
        try:
            items = load_roots()
        except (OSError, ValueError):
            return Response('NG: api/roots.json が壊れています', status=500, mimetype='text/plain')
        hit = [er for er in items if isinstance(er, dict) and norm(str(er.get('path', ''))) == key]
        if not hit:
            return Response('NG: 閲覧範囲に追加したフォルダではありません', status=404, mimetype='text/plain')
        if any(er.get('addedBy') != 'viewer' for er in hit):
            return Response('NG: 手で書いた設定のため、ここでは外せません', status=403, mimetype='text/plain')
        try:
            save_roots([er for er in items if er not in hit])
        except OSError:
            return Response('NG: api/roots.json に書けませんでした', status=500, mimetype='text/plain')
    return Response('OK: 閲覧範囲から外しました: ' + str(hit[0].get('name', '')), mimetype='text/plain')


# ---------------------------------------------------------------- 起動

if __name__ == '__main__':
    config = load_config()
    port = int(config.get('port', 8765)) if config else 8765
    host = 'localhost' if port == 80 else 'localhost:%d' % port
    print('hatohatoscope (Flask) : http://%s/all.html' % host)
    for pre in app.wsgi_app.prefixes:
        print('                        http://%s%s/all.html' % (host, pre))
    # 認証なしのため 127.0.0.1 限定は絶対に変えない（README のセキュリティ前提）
    app.run(host='127.0.0.1', port=port, threaded=True)
