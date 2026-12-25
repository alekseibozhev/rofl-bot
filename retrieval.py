"""Local SearXNG adapter and bounded public-page reading. No model calls."""
from base64 import b64encode
from html.parser import HTMLParser
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, getproxies, proxy_bypass
import zlib

MAX_BYTES = 512 * 1024
MAX_DECOMPRESSED = 2 * 1024 * 1024
MAX_TEXT = 12000
TIMEOUT = 15
SEARCH_LIMIT = 5
SEARCH_MIN_INTERVAL = 0.8
FALLBACK_ENGINES = 'bing,yahoo,google cse'
_SEARCH_LOCK = threading.Lock()
_LAST_SEARCH = 0.0
_REDDIT_TOKEN_LOCK = threading.Lock()
_REDDIT_TOKEN = {'token': None, 'expires': 0.0}

_TELEGRAM_POST_RE = re.compile(r'^/([A-Za-z0-9_]{3,})/(\d+)/?$')
_REDDIT_COMMENTS_RE = re.compile(r'^/(?:r/[^/]+/)?comments/([A-Za-z0-9]+)(?:/|$)', re.I)
_REDDIT_SHORT_RE = re.compile(r'^/([A-Za-z0-9]+)/?$')


def public_url(url):
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 32 for c in url):
        raise RuntimeError('Некорректный URL')
    try:
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
            raise ValueError()
        host = parts.hostname.encode('idna').decode().rstrip('.')
        port = parts.port or (443 if parts.scheme == 'https' else 80)
        if not 1 <= port <= 65535 or '%' in host or host.lower() == 'localhost' or host.lower().endswith('.localhost'):
            raise ValueError()
        try:
            if not ipaddress.ip_address(host).is_global:
                raise ValueError()
        except ValueError as exc:
            # A hostname is resolved below; an IP literal must already be public.
            if ':' in host or re.fullmatch(r'[\d.]+', host):
                raise ValueError() from exc
    except (ValueError, UnicodeError):
        raise RuntimeError('Разрешены только публичные HTTP/HTTPS URL без учётных данных') from None
    return parts, host, port


def public_addresses(host, port):
    try:
        addresses = list(dict.fromkeys(item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
        if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
            raise RuntimeError('Приватные, локальные и служебные адреса запрещены')
        return sorted(addresses, key=lambda ip: ':' in ip)
    except (OSError, ValueError):
        raise RuntimeError('Не удалось разрешить публичный адрес страницы') from None


_LOCAL_TLDS = ('.localhost', '.local', '.internal', '.lan', '.home', '.arpa')


def _is_public_fqdn(host):
    h = host.lower().rstrip('.')
    return '.' in h and not any(h.endswith(sfx) for sfx in _LOCAL_TLDS)


def open_public(url, timeout, method='GET', body=None, extra_headers=None):
    """Pin the validated IP, or tunnel public FQDNs through the configured HTTP proxy when local DNS is blocked."""
    parts, host, port = public_url(url)
    proxy = getproxies().get(parts.scheme) if not proxy_bypass(host) else None
    tunnel_host = None
    if proxy:
        try:
            tunnel_host = public_addresses(host, port)[0]
        except RuntimeError as exc:
            if 'Приватные' in str(exc) or not _is_public_fqdn(host):
                raise
            tunnel_host = host
    else:
        address = public_addresses(host, port)[0]
    connection = None
    try:
        if proxy:
            target = urlsplit(proxy if '://' in proxy else 'http://' + proxy)
            if target.scheme != 'http' or not target.hostname:
                raise RuntimeError('Чтение страниц поддерживает HTTP CONNECT прокси')
            connection = http.client.HTTPConnection(target.hostname, target.port or 80, timeout=timeout)
            headers = {}
            if target.username is not None:
                from urllib.parse import unquote
                auth = unquote(target.username) + ':' + unquote(target.password or '')
                headers['Proxy-Authorization'] = 'Basic ' + b64encode(auth.encode()).decode()
            connection.set_tunnel(tunnel_host, port, headers=headers)
        else:
            connection = http.client.HTTPConnection(address, port, timeout=timeout)
        connection.connect()
        if parts.scheme == 'https':
            connection.sock = ssl.create_default_context().wrap_socket(connection.sock, server_hostname=host)
        path = quote(parts.path or '/', safe="/%:@!$&'()*+,;=-._~")
        if parts.query:
            path += '?' + quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
        authority = f'[{host}]' if ':' in host else host
        if port != (443 if parts.scheme == 'https' else 80):
            authority += f':{port}'
        req_headers = {
            'Host': authority,
            'User-Agent': 'Mozilla/5.0',
            'Accept': 'text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5',
            'Accept-Encoding': 'gzip, deflate',
        }
        if extra_headers:
            req_headers.update(extra_headers)
        connection.request(method, path, body=body, headers=req_headers)
        return connection, connection.getresponse()
    except RuntimeError:
        if connection:
            connection.close()
        raise
    except (OSError, http.client.HTTPException, ValueError):
        if connection:
            connection.close()
        raise RuntimeError('Страница недоступна или истекло время ожидания') from None


def _read_bounded(response, deadline, limit=MAX_BYTES):
    body = bytearray()
    while len(body) <= limit:
        if time.monotonic() >= deadline:
            raise RuntimeError('Истекло время чтения страницы')
        chunk = response.read1(min(16384, limit + 1 - len(body)))
        if not chunk:
            break
        body.extend(chunk)
    return bytes(body[:limit]), len(body) > limit


def _decompress_body(raw, encoding):
    enc = (encoding or 'identity').strip().lower()
    if enc in ('', 'identity'):
        return raw, False
    if enc in ('gzip', 'x-gzip'):
        wbits = 16 + zlib.MAX_WBITS
    elif enc == 'deflate':
        wbits = zlib.MAX_WBITS
    else:
        raise RuntimeError('Сжатая страница не поддерживается')
    try:
        dec = zlib.decompressobj(wbits)
        out = dec.decompress(raw, MAX_DECOMPRESSED + 1)
        if len(out) <= MAX_DECOMPRESSED:
            out += dec.flush(MAX_DECOMPRESSED + 1 - len(out))
    except zlib.error:
        if enc == 'deflate':
            try:
                dec = zlib.decompressobj(-zlib.MAX_WBITS)
                out = dec.decompress(raw, MAX_DECOMPRESSED + 1)
                if len(out) <= MAX_DECOMPRESSED:
                    out += dec.flush(MAX_DECOMPRESSED + 1 - len(out))
            except zlib.error:
                raise RuntimeError('Некорректный сжатый ответ страницы') from None
        else:
            raise RuntimeError('Некорректный сжатый ответ страницы') from None
    truncated = len(out) > MAX_DECOMPRESSED or bool(dec.unconsumed_tail)
    return out[:MAX_DECOMPRESSED], truncated


def _extract_ld_json(raw_blocks):
    headline, description, article_body = '', '', ''

    def visit(obj):
        nonlocal headline, description, article_body
        if isinstance(obj, list):
            for item in obj:
                visit(item)
            return
        if not isinstance(obj, dict):
            return
        if not headline and isinstance(obj.get('headline'), str):
            headline = obj['headline'].strip()
        if not description and isinstance(obj.get('description'), str):
            description = obj['description'].strip()
        if isinstance(obj.get('articleBody'), str) and len(obj['articleBody'].strip()) > len(article_body):
            article_body = obj['articleBody'].strip()
        if '@graph' in obj:
            visit(obj['@graph'])

    for raw in raw_blocks:
        try:
            visit(json.loads(raw))
        except (ValueError, TypeError):
            continue
    return headline, description, article_body


class Document(HTMLParser):
    """Text extraction only: no scripts, forms, assets or browser execution."""
    VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
    SKIP = {'script', 'style', 'noscript', 'svg', 'nav', 'header', 'footer', 'form', 'button'}
    BLOCK = {'div', 'p', 'section', 'article', 'main', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'blockquote', 'pre', 'br'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.text, self.main, self.telegram, self.title = [], [], [], []
        self.meta = {}
        self._in_ld_json = False
        self._ld_buf = []
        self.ld_json = []

    def emit(self, text):
        skipped = any(tag in self.SKIP for tag, _ in self.stack)
        if not skipped:
            self.text.append(text)
            if any(tag in ('main', 'article') or '__main__' in classes for tag, classes in self.stack):
                self.main.append(text)
            if any('tgme_widget_message_text' in classes for _, classes in self.stack):
                self.telegram.append(text)

    def handle_starttag(self, tag, attrs):
        if len(self.stack) >= 256:
            raise RuntimeError('Слишком сложная HTML-страница')
        attributes = dict(attrs)
        if tag == 'meta':
            key = (attributes.get('property') or attributes.get('name') or '').strip().lower()
            content = (attributes.get('content') or '').strip()
            if key in ('og:title', 'twitter:title', 'og:description', 'twitter:description', 'description', 'og:site_name') and content:
                self.meta.setdefault(key, content)
        if tag == 'script' and (attributes.get('type') or '').strip().lower().startswith('application/ld+json'):
            if len(self.ld_json) < 4:
                self._in_ld_json = True
                self._ld_buf = []
        if tag in self.BLOCK:
            self.emit('\n')
        if tag not in self.VOID:
            classes = (attributes.get('class') or '').split()
            if attributes.get('role') == 'main':
                classes.append('__main__')
            self.stack.append((tag, classes))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == 'script' and self._in_ld_json:
            self._in_ld_json = False
            raw = ''.join(self._ld_buf).strip()
            if raw:
                self.ld_json.append(raw[:65536])
            self._ld_buf = []
        if tag in self.BLOCK:
            self.emit('\n')
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self._in_ld_json:
            if sum(len(x) for x in self._ld_buf) < 65536:
                self._ld_buf.append(data)
            return
        if any(tag == 'title' for tag, _ in self.stack):
            self.title.append(data)
        elif not any(tag == 'head' for tag, _ in self.stack):
            self.emit(data)

    @staticmethod
    def clean(parts):
        return '\n'.join(line for value in ''.join(parts).splitlines() if (line := re.sub(r'\s+', ' ', value).strip()))

    def result(self):
        ld_headline, ld_desc, ld_body = _extract_ld_json(self.ld_json)
        title = (self.clean(self.title) or self.meta.get('og:title')
                 or self.meta.get('twitter:title') or ld_headline)
        body = self.clean(self.telegram or self.main or self.text)
        if ld_body and len(body) < 200 and len(ld_body) > len(body):
            body = self.clean([ld_body])
        desc = self.meta.get('og:description') or self.meta.get('description') or self.meta.get('twitter:description') or ld_desc
        desc = self.clean([desc]) if desc else ''
        if desc and desc not in body:
            if not body:
                body = desc
            elif len(body) < 200:
                body = desc + '\n' + body
        return title, body


def _is_reddit_host(host):
    h = (host or '').lower()
    return h == 'reddit.com' or h.endswith('.reddit.com') or h == 'redd.it'


def _reddit_post_id(parts):
    host = (parts.hostname or '').lower()
    if host == 'redd.it':
        m = _REDDIT_SHORT_RE.match(parts.path or '')
        return m.group(1) if m else None
    if host == 'reddit.com' or host.endswith('.reddit.com'):
        m = _REDDIT_COMMENTS_RE.match(parts.path or '')
        return m.group(1) if m else None
    return None


def _reddit_oauth_token(client_id, client_secret, user_agent, deadline):
    now = time.time()
    with _REDDIT_TOKEN_LOCK:
        if _REDDIT_TOKEN['token'] and _REDDIT_TOKEN['expires'] > now + 30:
            return _REDDIT_TOKEN['token']
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError('Истекло время чтения страницы')
    auth = b64encode(f'{client_id}:{client_secret}'.encode()).decode()
    conn, resp = open_public(
        'https://www.reddit.com/api/v1/access_token',
        remaining,
        method='POST',
        body=b'grant_type=client_credentials',
        extra_headers={
            'Authorization': f'Basic {auth}',
            'User-Agent': user_agent,
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
        },
    )
    try:
        if not 200 <= resp.status < 300:
            raise RuntimeError(f'Reddit OAuth вернул HTTP {resp.status}')
        raw, _ = _read_bounded(resp, deadline, limit=65536)
        raw, _ = _decompress_body(raw, resp.getheader('Content-Encoding'))
        data = json.loads(raw.decode('utf-8', errors='replace'))
        token = data.get('access_token')
        if not token:
            raise RuntimeError('Reddit OAuth не вернул access_token')
        expires = now + max(60, int(data.get('expires_in') or 3600))
        with _REDDIT_TOKEN_LOCK:
            _REDDIT_TOKEN['token'] = token
            _REDDIT_TOKEN['expires'] = expires
        return token
    except (ValueError, TypeError):
        raise RuntimeError('Некорректный ответ Reddit OAuth') from None
    finally:
        resp.close()
        conn.close()


def _read_reddit_oauth(url, post_id, deadline):
    client_id = os.environ.get('REDDIT_CLIENT_ID', '').strip()
    client_secret = os.environ.get('REDDIT_CLIENT_SECRET', '').strip()
    if not client_id or not client_secret:
        return None
    user_agent = os.environ.get('REDDIT_USER_AGENT', '').strip() or 'python:rofl-bot:1.0'
    token = _reddit_oauth_token(client_id, client_secret, user_agent, deadline)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RuntimeError('Истекло время чтения страницы')
    api_url = f'https://oauth.reddit.com/comments/{post_id}?limit=10&depth=2&sort=top&raw_json=1'
    conn, resp = open_public(
        api_url,
        remaining,
        extra_headers={
            'Authorization': f'Bearer {token}',
            'User-Agent': user_agent,
            'Accept': 'application/json',
        },
    )
    try:
        if not 200 <= resp.status < 300:
            raise RuntimeError(f'Reddit API вернул HTTP {resp.status}')
        raw, truncated = _read_bounded(resp, deadline)
        raw, dec_trunc = _decompress_body(raw, resp.getheader('Content-Encoding'))
        payload = json.loads(raw.decode('utf-8', errors='replace'))
    except (ValueError, TypeError):
        raise RuntimeError('Некорректный JSON от Reddit API') from None
    finally:
        resp.close()
        conn.close()
    if not isinstance(payload, list) or not payload:
        raise RuntimeError('Reddit API вернул пустой ответ')
    post = (((payload[0].get('data') or {}).get('children') or [{}])[0]).get('data') or {}
    sub = post.get('subreddit_name_prefixed') or (f"r/{post['subreddit']}" if post.get('subreddit') else 'Reddit')
    title = f"[{sub}] {post.get('title', '').strip()}".strip()
    lines = []
    meta_bits = []
    if post.get('author'):
        meta_bits.append(f"u/{post['author']}")
    if post.get('score') is not None:
        meta_bits.append(f"score {post['score']}")
    if post.get('link_flair_text'):
        meta_bits.append(f"flair: {post['link_flair_text']}")
    if meta_bits:
        lines.append(' · '.join(meta_bits))
    selftext = (post.get('selftext') or '').strip()
    if selftext:
        lines.append(selftext)
    elif post.get('url') and not post.get('is_self'):
        lines.append(f"Вложение/ссылка: {post['url']}")
    comments = []
    if len(payload) > 1:
        for child in ((payload[1].get('data') or {}).get('children') or [])[:8]:
            cdata = child.get('data') or {}
            body = (cdata.get('body') or '').strip()
            if child.get('kind') != 't1' or not body or body in ('[deleted]', '[removed]'):
                continue
            cauthor = cdata.get('author') or 'anon'
            cscore = cdata.get('score')
            score_part = f' ({cscore})' if cscore is not None else ''
            comments.append(f'- u/{cauthor}{score_part}: {body[:500]}')
    if comments:
        lines.append('Топ-комментарии:\n' + '\n'.join(comments))
    text = '\n\n'.join(lines)
    return {
        'url': url,
        'title': title[:300],
        'text': text[:MAX_TEXT],
        'truncated': truncated or dec_trunc or len(text) > MAX_TEXT,
        'untrusted_data': True,
    }


def _is_youtube_video(parts):
    host = (parts.hostname or '').lower()
    if host in ('youtu.be', 'www.youtu.be'):
        return bool((parts.path or '').strip('/'))
    if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com'):
        return parts.path.startswith(('/watch', '/shorts/', '/live/'))
    return False


def _read_youtube_oembed(url, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    oembed_url = 'https://www.youtube.com/oembed?' + urlencode({'url': url, 'format': 'json'})
    try:
        conn, resp = open_public(oembed_url, remaining, extra_headers={'Accept': 'application/json'})
    except RuntimeError:
        return None
    try:
        if not 200 <= resp.status < 300:
            return None
        raw, _ = _read_bounded(resp, deadline, limit=65536)
        raw, _ = _decompress_body(raw, resp.getheader('Content-Encoding'))
        data = json.loads(raw.decode('utf-8', errors='replace'))
    except (RuntimeError, ValueError, TypeError, OSError, http.client.HTTPException):
        return None
    finally:
        resp.close()
        conn.close()
    title = str(data.get('title') or '').strip()
    author = str(data.get('author_name') or '').strip()
    if not title:
        return None
    lines = [f'Видео YouTube: {title}']
    if author:
        lines.append(f'Канал: {author}')
    return {'url': url, 'title': title[:300], 'text': '\n'.join(lines), 'truncated': False, 'untrusted_data': True}


def _normalize_url(url):
    parts, host, _ = public_url(url)
    if host.lower() in ('t.me', 'telegram.me') and not parts.query:
        m = _TELEGRAM_POST_RE.match(parts.path or '')
        if m and m.group(1).lower() not in ('s', 'c', 'joinchat', 'addstickers', 'proxy', 'socks'):
            return f'https://t.me/{m.group(1)}/{m.group(2)}?embed=1'
    return url


def read_url(url):
    deadline = time.monotonic() + TIMEOUT
    parts, host, _ = public_url(url)
    if post_id := _reddit_post_id(parts):
        if result := _read_reddit_oauth(url, post_id, deadline):
            return result
    if _is_youtube_video(parts):
        if result := _read_youtube_oembed(url, deadline):
            return result
    url = _normalize_url(url)
    for redirects in range(4):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError('Истекло время чтения страницы')
        parts, host, _ = public_url(url)
        if post_id := _reddit_post_id(parts):
            if result := _read_reddit_oauth(url, post_id, deadline):
                return result
        connection, response = open_public(url, remaining)
        try:
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader('Location')
                if not location or redirects == 3:
                    raise RuntimeError('Слишком много перенаправлений или нет адреса')
                url = urljoin(url, location)
                continue
            if not 200 <= response.status < 300:
                if response.status == 403 and _is_reddit_host(host):
                    raise RuntimeError('Reddit вернул HTTP 403 (блокирует анонимные запросы; нужен Reddit OAuth API в .env)')
                raise RuntimeError(f'Страница вернула HTTP {response.status}')
            content_type = response.headers.get_content_type()
            if content_type not in ('text/html', 'application/xhtml+xml', 'text/plain'):
                raise RuntimeError('Поддерживаются HTML и обычный текст')
            raw, body_truncated = _read_bounded(response, deadline, limit=MAX_BYTES)
            raw, dec_truncated = _decompress_body(raw, response.getheader('Content-Encoding'))
            charset = response.headers.get_content_charset() or 'utf-8'
            try:
                source = raw.decode(charset, errors='replace')
            except LookupError:
                source = raw.decode('utf-8', errors='replace')
        except (OSError, http.client.HTTPException):
            raise RuntimeError('Не удалось прочитать страницу') from None
        finally:
            response.close()
            connection.close()
        if content_type == 'text/plain':
            title, text = '', source.strip()
        else:
            document = Document()
            document.feed(source)
            title, text = document.result()
        return {'url': url, 'title': title[:300], 'text': text[:MAX_TEXT],
                'truncated': body_truncated or dec_truncated or len(text) > MAX_TEXT, 'untrusted_data': True}
    raise RuntimeError('Не удалось прочитать страницу')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('Перенаправление SearXNG запрещено')


def _searxng_query(endpoint, params):
    global _LAST_SEARCH
    if SEARCH_MIN_INTERVAL > 0:
        with _SEARCH_LOCK:
            wait = SEARCH_MIN_INTERVAL - (time.monotonic() - _LAST_SEARCH)
            if wait > 0:
                time.sleep(wait)
            _LAST_SEARCH = time.monotonic()
    url = endpoint + '/search?' + urlencode(params)
    try:
        opener = build_opener(ProxyHandler({}), NoRedirect())
        with opener.open(Request(url, headers={'Accept': 'application/json'}), timeout=TIMEOUT) as response:
            body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise RuntimeError('Ответ SearXNG слишком большой')
        data = json.loads(body)
        if not isinstance(data, dict) or not isinstance(data.get('results'), list):
            raise ValueError()
        return data
    except (OSError, ValueError, http.client.HTTPException):
        raise RuntimeError('Локальный SearXNG недоступен или вернул некорректный ответ; платного fallback нет') from None


def _extract_results(raw_results):
    results, seen = [], set()
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        link = item.get('url')
        try:
            public_url(link)
        except RuntimeError:
            continue
        if link in seen:
            continue
        seen.add(link)
        results.append({'title': str(item.get('title') or '')[:250], 'url': link,
                        'snippet': re.sub(r'<[^>]*>', '', str(item.get('content') or ''))[:700]})
        if len(results) >= SEARCH_LIMIT:
            break
    return results


def search(query):
    if not isinstance(query, str) or not query.strip():
        raise RuntimeError('Не задан поисковый запрос')
    endpoint = os.environ.get('SEARXNG_URL', 'http://127.0.0.1:8888').rstrip('/')
    try:
        parts = urlsplit(endpoint)
        if (parts.scheme != 'http' or parts.hostname not in ('127.0.0.1', '::1', 'localhost', 'searxng')
                or parts.username or parts.password or parts.query or parts.fragment):
            raise ValueError()
        port = parts.port or 80
        if not 1 <= port <= 65535:
            raise ValueError()
    except ValueError:
        raise RuntimeError('SEARXNG_URL должен указывать на фиксированный локальный HTTP endpoint') from None
    q = query[:1000]
    data = _searxng_query(endpoint, {'q': q, 'format': 'json', 'language': 'ru', 'safesearch': 0})
    results = _extract_results(data['results'])
    if not results and data.get('unresponsive_engines') and FALLBACK_ENGINES:
        fallback = _searxng_query(endpoint, {
            'q': q, 'format': 'json', 'language': 'all', 'safesearch': 0, 'engines': FALLBACK_ENGINES,
        })
        results = _extract_results(fallback['results'])
        if results:
            data = fallback
    payload = {'query': q, 'results': results, 'untrusted_data': True}
    if not results and isinstance(data.get('unresponsive_engines'), list) and data['unresponsive_engines']:
        engines = ', '.join(str(item[0]) for item in data['unresponsive_engines'] if isinstance(item, list) and item)
        payload['error'] = f'поисковики временно не ответили ({engines}); поиск не сработал'
    return payload
