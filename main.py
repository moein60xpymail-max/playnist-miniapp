from __future__ import annotations
import hashlib, hmac, json, os, re, time
from datetime import datetime, timezone
from typing import Any, Optional
import httpx
import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

DATABASE_URL = os.getenv('DATABASE_URL', '')
SYNC_SECRET = os.getenv('PLAYNIST_SYNC_SECRET', '')
JWT_SECRET = os.getenv('APP_JWT_SECRET', '')
BOT_TOKEN = os.getenv('BOT_TOKEN', '').strip()
ALLOWED = {int(x) for x in re.findall(r'\d+', os.getenv('APP_ALLOWED_USER_IDS',''))}
TOKEN_TTL = 60 * 60 * 24 * 30
TG_API = f'https://api.telegram.org/bot{BOT_TOKEN}' if BOT_TOKEN else ''
TG_FILE = f'https://api.telegram.org/file/bot{BOT_TOKEN}/' if BOT_TOKEN else ''

app = FastAPI(title='Playnist API v0.4.2', docs_url=None, redoc_url=None, openapi_url=None)
_login_attempts: dict[str, list[int]] = {}
# short-lived cache for getFile results: file_id -> (file_path, expires_at)
_file_path_cache: dict[str, tuple[str, float]] = {}

app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],
    allow_credentials=False,
    allow_methods=['GET', 'POST', 'DELETE', 'OPTIONS', 'HEAD'],
    allow_headers=['Authorization', 'Content-Type', 'X-Playnist-Sync-Key', 'Range'],
    expose_headers=['Content-Range', 'Accept-Ranges', 'Content-Length', 'Content-Type'],
)


class LoginCode(BaseModel):
    user_id: int
    code: str = Field(min_length=6, max_length=6, pattern=r'^\d{6}$')
    ttl_seconds: int = Field(default=300, ge=60, le=600)


class ExchangeCode(BaseModel):
    code: str = Field(min_length=6, max_length=6, pattern=r'^\d{6}$')


class Snapshot(BaseModel):
    user_id: int
    payload: dict[str, Any]


class ImportChannel(BaseModel):
    user_id: int
    channel: dict[str, Any]


class ImportSessionCreate(BaseModel):
    artist: str = Field(min_length=1, max_length=160)
    album: str = Field(min_length=1, max_length=200)
    summary: str = Field(default='', max_length=5000)
    mode: str = Field(default='album', pattern='^(album|single)$')


class ImportEvent(BaseModel):
    user_id: int
    chat_id: int
    message_id: int
    kind: str = Field(pattern='^(cover|summary|track)$')
    file_id: str = ''
    file_unique_id: str = ''
    title: str = ''
    performer: str = ''
    file_name: str = ''
    caption: str = ''
    mime_type: str = ''
    duration: Optional[int] = Field(default=None, ge=0, le=86400)


def db():
    if not DATABASE_URL:
        raise HTTPException(503, 'DATABASE_URL تنظیم نشده است.')
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)


def init_db():
    with db() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS playnist_snapshots (
            user_id BIGINT PRIMARY KEY, payload JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())''')
        c.execute('''CREATE TABLE IF NOT EXISTS playnist_login_codes (
            user_id BIGINT PRIMARY KEY, code_hash TEXT NOT NULL, expires_at BIGINT NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS playnist_import_channels (
            user_id BIGINT PRIMARY KEY, channel JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())''')
        c.execute('''CREATE TABLE IF NOT EXISTS playnist_import_sessions (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            artist VARCHAR(160) NOT NULL,
            album VARCHAR(200) NOT NULL,
            mode VARCHAR(10) NOT NULL CHECK (mode IN ('album','single')),
            summary TEXT NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'active' CHECK (status IN ('active','completed')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            completed_at TIMESTAMPTZ
        )''')
        c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS playnist_one_active_import
                     ON playnist_import_sessions(user_id) WHERE status='active'""")
        c.execute('''CREATE TABLE IF NOT EXISTS playnist_catalog_tracks (
            id BIGSERIAL PRIMARY KEY,
            session_id BIGINT NOT NULL REFERENCES playnist_import_sessions(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            message_id BIGINT NOT NULL,
            file_id TEXT NOT NULL,
            file_unique_id TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            performer TEXT NOT NULL DEFAULT '',
            file_name TEXT NOT NULL DEFAULT '',
            track_order INTEGER NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE(user_id, message_id)
        )''')
        c.execute('''CREATE TABLE IF NOT EXISTS playnist_catalog_covers (
            id BIGSERIAL PRIMARY KEY,
            session_id BIGINT NOT NULL UNIQUE REFERENCES playnist_import_sessions(id) ON DELETE CASCADE,
            file_id TEXT NOT NULL,
            file_unique_id TEXT NOT NULL DEFAULT '',
            message_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )''')
        # Safe additive migration: duration for tracks (nullable for existing rows)
        c.execute('''ALTER TABLE playnist_catalog_tracks
                     ADD COLUMN IF NOT EXISTS duration INTEGER''')
        c.execute("""ALTER TABLE playnist_catalog_tracks
                     ADD COLUMN IF NOT EXISTS mime_type TEXT NOT NULL DEFAULT ''""")
        c.execute('''CREATE TABLE IF NOT EXISTS playnist_favorites (
            user_id BIGINT NOT NULL,
            track_id BIGINT NOT NULL REFERENCES playnist_catalog_tracks(id) ON DELETE CASCADE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, track_id)
        )''')


@app.on_event('startup')
def startup():
    if len(SYNC_SECRET) < 32 or len(JWT_SECRET) < 32:
        raise RuntimeError('PLAYNIST_SYNC_SECRET و APP_JWT_SECRET باید حداقل ۳۲ کاراکتر باشند.')
    if not ALLOWED:
        raise RuntimeError('APP_ALLOWED_USER_IDS باید شناسهٔ عددی مالک بات را داشته باشد.')
    init_db()


@app.get('/health')
def health():
    try:
        with db() as c:
            c.execute('SELECT 1')
        return {
            'ok': True,
            'database': 'connected',
            'version': '0.4.2',
            'media_proxy': bool(BOT_TOKEN),
        }
    except Exception:
        raise HTTPException(503, 'Database unavailable')


def check_sync(secret: str):
    if not hmac.compare_digest(secret or '', SYNC_SECRET):
        raise HTTPException(401, 'Unauthorized')


@app.post('/internal/v1/snapshot')
def receive_snapshot(body: Snapshot, x_playnist_sync_key: str = Header(default='')):
    check_sync(x_playnist_sync_key)
    if ALLOWED and body.user_id not in ALLOWED:
        raise HTTPException(403, 'User not allowed')
    with db() as c:
        c.execute('''INSERT INTO playnist_snapshots(user_id,payload,updated_at) VALUES(%s,%s,now())
                     ON CONFLICT(user_id) DO UPDATE SET payload=EXCLUDED.payload, updated_at=now()''',
                  (body.user_id, Jsonb(body.payload)))
    return {'ok': True}


@app.post('/internal/v1/import-channel')
def receive_import_channel(body: ImportChannel, x_playnist_sync_key: str = Header(default='')):
    check_sync(x_playnist_sync_key)
    if ALLOWED and body.user_id not in ALLOWED:
        raise HTTPException(403, 'User not allowed')
    channel = body.channel
    if not channel.get('chat_id'):
        raise HTTPException(400, 'Invalid channel data')
    with db() as c:
        c.execute('''INSERT INTO playnist_import_channels(user_id,channel,updated_at) VALUES(%s,%s,now())
                     ON CONFLICT(user_id) DO UPDATE SET channel=EXCLUDED.channel, updated_at=now()''',
                  (body.user_id, Jsonb(channel)))
    return {'ok': True}


@app.post('/api/v1/import/sessions')
def create_import_session(body: ImportSessionCreate, authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        active = c.execute(
            "SELECT id FROM playnist_import_sessions WHERE user_id=%s AND status='active'",
            (uid,),
        ).fetchone()
        if active:
            raise HTTPException(409, 'یک نشست ورود فعال داری؛ ابتدا آن را تکمیل یا لغو کن.')
        row = c.execute(
            '''INSERT INTO playnist_import_sessions(user_id,artist,album,mode,summary)
               VALUES(%s,%s,%s,%s,%s) RETURNING id,artist,album,mode,status,created_at''',
            (uid, body.artist.strip(), body.album.strip(), body.mode, body.summary.strip()),
        ).fetchone()
    return dict(row)


@app.get('/api/v1/import/sessions/active')
def active_import_session(authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        row = c.execute(
            "SELECT id,artist,album,mode,summary,status,created_at FROM playnist_import_sessions WHERE user_id=%s AND status='active'",
            (uid,),
        ).fetchone()
        if not row:
            return {'active': False}
        tracks = c.execute(
            'SELECT id,message_id,title,performer,file_name,track_order,duration FROM playnist_catalog_tracks WHERE session_id=%s ORDER BY track_order',
            (row['id'],),
        ).fetchall()
        cover = c.execute(
            'SELECT message_id FROM playnist_catalog_covers WHERE session_id=%s',
            (row['id'],),
        ).fetchone()
    return {
        'active': True,
        'session': dict(row),
        'cover_received': bool(cover),
        'tracks': [dict(x) for x in tracks],
    }


@app.post('/api/v1/import/sessions/{session_id}/complete')
def complete_import_session(session_id: int, authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        row = c.execute(
            "SELECT id FROM playnist_import_sessions WHERE id=%s AND user_id=%s AND status='active' FOR UPDATE",
            (session_id, uid),
        ).fetchone()
        if not row:
            raise HTTPException(404, 'نشست فعال پیدا نشد.')
        count = c.execute(
            'SELECT count(*) AS n FROM playnist_catalog_tracks WHERE session_id=%s',
            (session_id,),
        ).fetchone()['n']
        if count < 1:
            raise HTTPException(400, 'برای تکمیل ورود، حداقل یک فایل صوتی باید دریافت شده باشد.')
        c.execute(
            "UPDATE playnist_import_sessions SET status='completed',completed_at=now() WHERE id=%s AND user_id=%s AND status='active'",
            (session_id, uid),
        )
    return {'ok': True, 'session_id': session_id, 'tracks': count}


@app.get('/api/v1/catalog')
def catalog(authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        rows = c.execute(
            '''SELECT s.id,s.artist,s.album,s.mode,s.summary,s.status,s.created_at,
                      count(t.id) AS track_count,
                      EXISTS(SELECT 1 FROM playnist_catalog_covers cv WHERE cv.session_id=s.id) AS has_cover
               FROM playnist_import_sessions s
               LEFT JOIN playnist_catalog_tracks t ON t.session_id=s.id
               WHERE s.user_id=%s AND s.status='completed'
               GROUP BY s.id
               ORDER BY s.created_at DESC''',
            (uid,),
        ).fetchall()
    items = []
    for x in rows:
        d = dict(x)
        d['has_cover'] = bool(d.get('has_cover'))
        items.append(d)
    return {'items': items}


@app.get('/api/v1/catalog/{session_id}')
def catalog_album(session_id: int, authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        row = c.execute(
            "SELECT id,artist,album,mode,summary,status,created_at FROM playnist_import_sessions WHERE id=%s AND user_id=%s AND status='completed'",
            (session_id, uid),
        ).fetchone()
        if not row:
            raise HTTPException(404, 'آلبوم پیدا نشد.')
        tracks = c.execute(
            '''SELECT t.id,t.title,t.performer,t.file_name,t.track_order,t.duration,t.mime_type,
                      EXISTS(SELECT 1 FROM playnist_favorites f WHERE f.user_id=%s AND f.track_id=t.id) AS liked
               FROM playnist_catalog_tracks t WHERE t.session_id=%s ORDER BY t.track_order''',
            (uid, session_id),
        ).fetchall()
        cover = c.execute(
            'SELECT id FROM playnist_catalog_covers WHERE session_id=%s',
            (session_id,),
        ).fetchone()
    return {
        'album': dict(row),
        'tracks': [dict(x) for x in tracks],
        'has_cover': bool(cover),
        'track_count': len(tracks),
    }


@app.get('/api/v1/artists')
def catalog_artists(authorization: str = Header(default='')):
    """Aggregate completed catalog albums by artist name."""
    uid = auth_user(authorization)
    with db() as c:
        rows = c.execute(
            '''SELECT s.artist,
                      count(DISTINCT s.id) AS album_count,
                      count(t.id) AS track_count,
                      min(s.id) AS sample_session_id
               FROM playnist_import_sessions s
               LEFT JOIN playnist_catalog_tracks t ON t.session_id=s.id
               WHERE s.user_id=%s AND s.status='completed'
               GROUP BY s.artist
               ORDER BY s.artist''',
            (uid,),
        ).fetchall()
        # pick a cover session per artist (most recent album that has a cover)
        covers = c.execute(
            '''SELECT DISTINCT ON (s.artist) s.artist, s.id AS session_id
               FROM playnist_import_sessions s
               JOIN playnist_catalog_covers cv ON cv.session_id=s.id
               WHERE s.user_id=%s AND s.status='completed'
               ORDER BY s.artist, s.created_at DESC''',
            (uid,),
        ).fetchall()
    cover_map = {r['artist']: r['session_id'] for r in covers}
    items = []
    for r in rows:
        d = dict(r)
        d['cover_session_id'] = cover_map.get(r['artist'])
        items.append(d)
    return {'items': items}


@app.get('/api/v1/artists/{artist_name}')
def catalog_artist_detail(artist_name: str, authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        rows = c.execute(
            '''SELECT s.id,s.artist,s.album,s.mode,s.summary,s.created_at,
                      count(t.id) AS track_count,
                      EXISTS(SELECT 1 FROM playnist_catalog_covers cv WHERE cv.session_id=s.id) AS has_cover
               FROM playnist_import_sessions s
               LEFT JOIN playnist_catalog_tracks t ON t.session_id=s.id
               WHERE s.user_id=%s AND s.status='completed' AND s.artist=%s
               GROUP BY s.id
               ORDER BY s.created_at DESC''',
            (uid, artist_name),
        ).fetchall()
    if not rows:
        raise HTTPException(404, 'آرتیست در کاتالوگ پیدا نشد.')
    items = []
    for x in rows:
        d = dict(x)
        d['has_cover'] = bool(d.get('has_cover'))
        items.append(d)
    return {'artist': artist_name, 'albums': items, 'album_count': len(items)}



@app.get('/api/v1/tracks')
def all_tracks(authorization: str = Header(default=''), q: str = Query(default=''), artist: str = Query(default='')):
    """All tracks across completed albums, optional search and artist filter."""
    uid = auth_user(authorization)
    with db() as c:
        sql = (
            "SELECT t.id, t.title, t.performer, t.file_name, t.track_order, t.duration, t.mime_type, "
            "s.id AS session_id, s.artist, s.album, s.mode, "
            "EXISTS(SELECT 1 FROM playnist_catalog_covers cv WHERE cv.session_id=s.id) AS has_cover, "
            "EXISTS(SELECT 1 FROM playnist_favorites f WHERE f.user_id=%s AND f.track_id=t.id) AS liked "
            "FROM playnist_catalog_tracks t "
            "JOIN playnist_import_sessions s ON s.id=t.session_id "
            "WHERE s.user_id=%s AND s.status='completed' "
        )
        params = [uid, uid]
        if artist.strip():
            sql += " AND s.artist=%s"
            params.append(artist.strip())
        if q.strip():
            sql += " AND (t.title ILIKE %s OR t.performer ILIKE %s OR t.file_name ILIKE %s OR s.album ILIKE %s OR s.artist ILIKE %s)"
            like = '%' + q.strip() + '%'
            params.extend([like, like, like, like, like])
        sql += " ORDER BY s.artist, s.album, t.track_order"
        rows = c.execute(sql, params).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d['has_cover'] = bool(d.get('has_cover'))
        d['liked'] = bool(d.get('liked'))
        items.append(d)
    return {'items': items, 'total': len(items)}


@app.get('/api/v1/favorites')
def list_favorites(authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        rows = c.execute(
            "SELECT t.id, t.title, t.performer, t.file_name, t.track_order, t.duration, t.mime_type, "
            "s.id AS session_id, s.artist, s.album, s.mode, "
            "EXISTS(SELECT 1 FROM playnist_catalog_covers cv WHERE cv.session_id=s.id) AS has_cover, "
            "f.created_at AS liked_at "
            "FROM playnist_favorites f "
            "JOIN playnist_catalog_tracks t ON t.id=f.track_id "
            "JOIN playnist_import_sessions s ON s.id=t.session_id "
            "WHERE f.user_id=%s AND s.user_id=%s AND s.status='completed' "
            "ORDER BY f.created_at DESC",
            (uid, uid),
        ).fetchall()
    items = []
    for r in rows:
        d = dict(r)
        d['has_cover'] = bool(d.get('has_cover'))
        d['liked'] = True
        items.append(d)
    return {'items': items, 'total': len(items)}


@app.post('/api/v1/favorites/{track_id}')
def add_favorite(track_id: int, authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        row = c.execute(
            "SELECT t.id FROM playnist_catalog_tracks t "
            "JOIN playnist_import_sessions s ON s.id=t.session_id "
            "WHERE t.id=%s AND s.user_id=%s AND s.status='completed'",
            (track_id, uid),
        ).fetchone()
        if not row:
            raise HTTPException(404, 'ترک پیدا نشد.')
        c.execute(
            "INSERT INTO playnist_favorites(user_id, track_id) VALUES(%s,%s) ON CONFLICT DO NOTHING",
            (uid, track_id),
        )
    return {'ok': True, 'track_id': track_id, 'liked': True}


@app.delete('/api/v1/favorites/{track_id}')
def remove_favorite(track_id: int, authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        c.execute(
            "DELETE FROM playnist_favorites WHERE user_id=%s AND track_id=%s",
            (uid, track_id),
        )
    return {'ok': True, 'track_id': track_id, 'liked': False}


@app.delete('/api/v1/import/sessions/{session_id}')
def delete_import_session(session_id: int, authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        row = c.execute(
            'DELETE FROM playnist_import_sessions WHERE id=%s AND user_id=%s RETURNING id',
            (session_id, uid),
        ).fetchone()
    if not row:
        raise HTTPException(404, 'نشست یا آلبوم پیدا نشد.')
    return {'ok': True, 'deleted_id': session_id}


@app.delete('/api/v1/catalog/empty')
def delete_empty_catalog(authorization: str = Header(default='')):
    uid = auth_user(authorization)
    with db() as c:
        rows = c.execute(
            '''DELETE FROM playnist_import_sessions s
               WHERE s.user_id=%s AND s.status='completed'
                 AND NOT EXISTS (
                     SELECT 1 FROM playnist_catalog_tracks t WHERE t.session_id=s.id
                 )
               RETURNING s.id''',
            (uid,),
        ).fetchall()
    return {'ok': True, 'deleted': len(rows)}


@app.post('/internal/v1/import/event')
def receive_import_event(body: ImportEvent, x_playnist_sync_key: str = Header(default='')):
    check_sync(x_playnist_sync_key)
    if body.user_id not in ALLOWED:
        raise HTTPException(403, 'User not allowed')
    with db() as c:
        channel = c.execute(
            'SELECT channel FROM playnist_import_channels WHERE user_id=%s',
            (body.user_id,),
        ).fetchone()
        if not channel or int(channel['channel'].get('chat_id', 0)) != body.chat_id:
            raise HTTPException(403, 'Not the registered import channel')
        session = c.execute(
            "SELECT id,mode FROM playnist_import_sessions WHERE user_id=%s AND status='active'",
            (body.user_id,),
        ).fetchone()
        if not session:
            raise HTTPException(409, 'No active import session')
        sid = int(session['id'])
        if body.kind == 'cover':
            if not body.file_id:
                raise HTTPException(400, 'Cover file_id required')
            c.execute(
                '''INSERT INTO playnist_catalog_covers(session_id,file_id,file_unique_id,message_id)
                   VALUES(%s,%s,%s,%s) ON CONFLICT(session_id) DO UPDATE SET
                   file_id=EXCLUDED.file_id,file_unique_id=EXCLUDED.file_unique_id,message_id=EXCLUDED.message_id''',
                (sid, body.file_id, body.file_unique_id, body.message_id),
            )
        elif body.kind == 'track':
            if not body.file_id:
                raise HTTPException(400, 'Track file_id required')
            n = c.execute(
                'SELECT count(*) AS n FROM playnist_catalog_tracks WHERE session_id=%s',
                (sid,),
            ).fetchone()['n']
            c.execute(
                '''INSERT INTO playnist_catalog_tracks(
                       session_id,user_id,message_id,file_id,file_unique_id,
                       title,performer,file_name,track_order,duration,mime_type)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(user_id,message_id) DO NOTHING''',
                (
                    sid,
                    body.user_id,
                    body.message_id,
                    body.file_id,
                    body.file_unique_id,
                    body.title or body.caption or body.file_name,
                    body.performer,
                    body.file_name,
                    int(n) + 1,
                    body.duration,
                    body.mime_type or '',
                ),
            )
        else:
            c.execute(
                'UPDATE playnist_import_sessions SET summary=%s WHERE id=%s',
                (body.caption, sid),
            )
    return {'ok': True, 'session_id': sid, 'kind': body.kind}


@app.post('/internal/v1/login-code')
def receive_login_code(body: LoginCode, x_playnist_sync_key: str = Header(default='')):
    check_sync(x_playnist_sync_key)
    if ALLOWED and body.user_id not in ALLOWED:
        raise HTTPException(403, 'User not allowed')
    digest = hmac.new(SYNC_SECRET.encode(), body.code.encode(), hashlib.sha256).hexdigest()
    with db() as c:
        c.execute(
            '''INSERT INTO playnist_login_codes(user_id,code_hash,expires_at) VALUES(%s,%s,%s)
               ON CONFLICT(user_id) DO UPDATE SET code_hash=EXCLUDED.code_hash, expires_at=EXCLUDED.expires_at''',
            (body.user_id, digest, int(time.time()) + body.ttl_seconds),
        )
    return {'ok': True}


@app.post('/api/v1/auth/exchange')
def exchange(body: ExchangeCode, request: Request):
    ip = request.client.host if request.client else 'unknown'
    now = int(time.time())
    attempts = [t for t in _login_attempts.get(ip, []) if now - t < 300]
    if len(attempts) >= 8:
        raise HTTPException(429, 'تلاش‌های زیاد؛ پنج دقیقه بعد دوباره امتحان کن.')
    attempts.append(now)
    _login_attempts[ip] = attempts
    digest = hmac.new(SYNC_SECRET.encode(), body.code.encode(), hashlib.sha256).hexdigest()
    with db() as c:
        row = c.execute(
            'DELETE FROM playnist_login_codes WHERE code_hash=%s AND expires_at >= %s RETURNING user_id',
            (digest, int(time.time())),
        ).fetchone()
    if not row:
        raise HTTPException(401, 'کد اشتباه یا منقضی شده است؛ از بات کد تازه بگیر.')
    uid = int(row['user_id'])
    if ALLOWED and uid not in ALLOWED:
        raise HTTPException(403, 'اجازهٔ دسترسی نداری.')
    now = int(time.time())
    payload = {'sub': str(uid), 'iat': now, 'exp': now + TOKEN_TTL}
    head = {'alg': 'HS256', 'typ': 'JWT'}
    b64 = lambda x: __import__('base64').urlsafe_b64encode(x).rstrip(b'=').decode()
    signing = b64(json.dumps(head, separators=(',', ':')).encode()) + '.' + b64(
        json.dumps(payload, separators=(',', ':')).encode()
    )
    sig = hmac.new(JWT_SECRET.encode(), signing.encode(), hashlib.sha256).digest()
    return {'access_token': signing + '.' + b64(sig), 'token_type': 'bearer', 'expires_in': TOKEN_TTL}


def _verify_jwt(token: str) -> int:
    a, b, s = token.split('.')
    dec = lambda x: __import__('base64').urlsafe_b64decode(x + '=' * (-len(x) % 4))
    expected = hmac.new(JWT_SECRET.encode(), (a + '.' + b).encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, dec(s)):
        raise ValueError()
    p = json.loads(dec(b))
    uid = int(p['sub'])
    if int(p['exp']) < int(time.time()):
        raise ValueError()
    if ALLOWED and uid not in ALLOWED:
        raise ValueError()
    return uid


def auth_user(authorization: str) -> int:
    if not authorization.startswith('Bearer '):
        raise HTTPException(401, 'ابتدا وارد شو.')
    try:
        return _verify_jwt(authorization[7:].strip())
    except Exception:
        raise HTTPException(401, 'نشست نامعتبر یا منقضی است.')


def auth_user_flexible(authorization: str = '', access_token: str = '') -> int:
    """Auth via Bearer header or access_token query (needed for audio/img tags)."""
    token = ''
    if authorization and authorization.startswith('Bearer '):
        token = authorization[7:].strip()
    elif access_token:
        token = access_token.strip()
    if not token:
        raise HTTPException(401, 'ابتدا وارد شو.')
    try:
        return _verify_jwt(token)
    except Exception:
        raise HTTPException(401, 'نشست نامعتبر یا منقضی است.')


def snapshot_for(uid: int):
    with db() as c:
        row = c.execute(
            'SELECT payload,updated_at FROM playnist_snapshots WHERE user_id=%s',
            (uid,),
        ).fetchone()
    if not row:
        raise HTTPException(404, 'هنوز اطلاعاتی از بات دریافت نشده است. بات را بررسی کن.')
    data = row['payload']
    data['synced_at'] = row['updated_at'].isoformat() if row['updated_at'] else None
    return data


@app.get('/api/v1/dashboard')
def dashboard(authorization: str = Header(default='')):
    uid = auth_user(authorization)
    d = snapshot_for(uid)
    return d.get('dashboard', {})


@app.get('/api/v1/archives')
def archives(authorization: str = Header(default='')):
    uid = auth_user(authorization)
    d = snapshot_for(uid)
    return {
        'items': d.get('archives', []),
        'total': len(d.get('archives', [])),
        'synced_at': d.get('synced_at'),
    }



@app.get('/api/v1/media/status')
def media_status(authorization: str = Header(default='')):
    """Check whether media proxy is configured (does not expose secrets)."""
    uid = auth_user(authorization)
    return {
        'ok': True,
        'media_proxy': bool(BOT_TOKEN),
        'bot_token_configured': bool(BOT_TOKEN) and len(BOT_TOKEN) > 20,
        'user_id': uid,
    }

# ─── Media proxy (Telegram file streaming) ───────────────────────────────────

def _resolve_telegram_file_path(file_id: str) -> str:
    """Resolve Telegram file_id to a downloadable file_path. Cached ~50 minutes."""
    if not BOT_TOKEN:
        raise HTTPException(503, 'پراکسی رسانه پیکربندی نشده است (BOT_TOKEN).')
    now = time.time()
    cached = _file_path_cache.get(file_id)
    if cached and cached[1] > now:
        return cached[0]
    try:
        with httpx.Client(timeout=20.0) as client:
            r = client.get(f'{TG_API}/getFile', params={'file_id': file_id})
            data = r.json()
            if not data.get('ok') or not data.get('result', {}).get('file_path'):
                raise HTTPException(502, 'دریافت مسیر فایل از تلگرام ناموفق بود.')
            path = data['result']['file_path']
            # Telegram file links are valid for at least 1 hour
            _file_path_cache[file_id] = (path, now + 50 * 60)
            # prune old entries occasionally
            if len(_file_path_cache) > 500:
                expired = [k for k, v in _file_path_cache.items() if v[1] <= now]
                for k in expired:
                    _file_path_cache.pop(k, None)
            return path
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f'خطا در ارتباط با تلگرام: {type(exc).__name__}')


def _stream_telegram_file(file_id: str, request: Request, default_mime: str = 'application/octet-stream'):
    """Stream a Telegram file with optional Range support for seeking."""
    file_path = _resolve_telegram_file_path(file_id)
    url = TG_FILE + file_path
    range_header = request.headers.get('range') or request.headers.get('Range')
    headers = {}
    if range_header:
        headers['Range'] = range_header

    client = httpx.Client(timeout=httpx.Timeout(30.0, read=300.0), follow_redirects=True)
    try:
        upstream = client.send(
            client.build_request('GET', url, headers=headers),
            stream=True,
        )
    except Exception as exc:
        client.close()
        raise HTTPException(502, f'خطا در دریافت فایل: {type(exc).__name__}')

    if upstream.status_code not in (200, 206):
        try:
            body = upstream.read()[:200]
        except Exception:
            body = b''
        upstream.close()
        client.close()
        raise HTTPException(502, f'دریافت فایل از تلگرام ناموفق بود ({upstream.status_code}).')

    content_type = upstream.headers.get('content-type') or default_mime
    # Force audio mime when telegram returns generic type
    if default_mime.startswith('audio/') and (not content_type or content_type in ('application/octet-stream', 'binary/octet-stream')):
        content_type = default_mime
    if default_mime.startswith('image/') and (not content_type or 'octet-stream' in content_type):
        content_type = default_mime

    content_length = upstream.headers.get('content-length')
    content_range = upstream.headers.get('content-range')
    accept_ranges = upstream.headers.get('accept-ranges') or 'bytes'

    resp_headers = {
        'Accept-Ranges': accept_ranges,
        'Cache-Control': 'private, max-age=3600',
        'Content-Disposition': 'inline',
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Expose-Headers': 'Content-Range, Accept-Ranges, Content-Length, Content-Type',
    }
    if content_length:
        resp_headers['Content-Length'] = content_length
    if content_range:
        resp_headers['Content-Range'] = content_range

    def generate():
        try:
            for chunk in upstream.iter_bytes(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            try:
                upstream.close()
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass

    return StreamingResponse(
        generate(),
        status_code=upstream.status_code,
        media_type=content_type,
        headers=resp_headers,
    )


@app.get('/api/v1/media/cover/{session_id}')
def media_cover(session_id: int, request: Request, authorization: str = Header(default=''), access_token: str = Query(default='')):
    """Stream album cover image. Auth required. Never exposes file_id to client."""
    uid = auth_user_flexible(authorization, access_token)
    with db() as c:
        row = c.execute(
            '''SELECT cv.file_id
               FROM playnist_catalog_covers cv
               JOIN playnist_import_sessions s ON s.id=cv.session_id
               WHERE cv.session_id=%s AND s.user_id=%s''',
            (session_id, uid),
        ).fetchone()
    if not row:
        raise HTTPException(404, 'کاور پیدا نشد.')
    return _stream_telegram_file(row['file_id'], request, default_mime='image/jpeg')


@app.get('/api/v1/media/track/{track_id}')
def media_track(track_id: int, request: Request, authorization: str = Header(default=''), access_token: str = Query(default='')):
    """Stream audio track with Range support for seeking. Auth required."""
    uid = auth_user_flexible(authorization, access_token)
    with db() as c:
        row = c.execute(
            '''SELECT t.file_id, t.mime_type, t.file_name
               FROM playnist_catalog_tracks t
               WHERE t.id=%s AND t.user_id=%s''',
            (track_id, uid),
        ).fetchone()
    if not row:
        raise HTTPException(404, 'ترک پیدا نشد.')
    mime = (row.get('mime_type') or '').strip() or 'audio/mpeg'
    return _stream_telegram_file(row['file_id'], request, default_mime=mime)


@app.head('/api/v1/media/track/{track_id}')
def media_track_head(track_id: int, request: Request, authorization: str = Header(default=''), access_token: str = Query(default='')):
    """HEAD for duration/size probing without downloading body."""
    uid = auth_user_flexible(authorization, access_token)
    with db() as c:
        row = c.execute(
            '''SELECT t.file_id, t.mime_type
               FROM playnist_catalog_tracks t
               WHERE t.id=%s AND t.user_id=%s''',
            (track_id, uid),
        ).fetchone()
    if not row:
        raise HTTPException(404, 'ترک پیدا نشد.')
    file_path = _resolve_telegram_file_path(row['file_id'])
    url = TG_FILE + file_path
    try:
        with httpx.Client(timeout=20.0) as client:
            r = client.head(url)
            headers = {
                'Accept-Ranges': r.headers.get('accept-ranges', 'bytes'),
                'Cache-Control': 'private, max-age=3600',
            }
            if r.headers.get('content-length'):
                headers['Content-Length'] = r.headers['content-length']
            mime = (row.get('mime_type') or '').strip() or r.headers.get('content-type') or 'audio/mpeg'
            return Response(status_code=200, media_type=mime, headers=headers)
    except Exception:
        return Response(status_code=200, media_type='audio/mpeg', headers={'Accept-Ranges': 'bytes'})
