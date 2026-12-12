#!/usr/bin/env python3
"""Atualiza os dados do painel da Aliança Incêndios Florestais Zero na Amazônia.

Roda no GitHub Actions (precisa de internet). Gera agregados pequenos em data/*.json,
apenas para o bioma Amazônia. Cada fonte é independente: se uma falhar, o arquivo
anterior é mantido e o status fica registrado em data/meta.json.

Fontes:
  INPE Programa Queimadas  https://dataserver-coids.inpe.br/queimadas/queimadas/focos/csv/
  NASA FIRMS (API area)    https://firms.modaps.eosdis.nasa.gov/api/area/   (env FIRMS_MAP_KEY)
  MapBiomas Fogo (estatísticas, Coleção 5.1)  https://brasil.mapbiomas.org/en/estatisticas/
  Limite do bioma Amazônia: TerraBrasilis/INPE (WFS) ou IBGE (WFS), simplificado.

Uso:
  python scripts/update_data.py            # atualização diária
  python scripts/update_data.py --backfill # refaz as séries históricas completas
"""
import argparse, csv, datetime as dt, io, json, math, os, re, sys, time, traceback, unicodedata, zipfile

import requests
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, 'data')
CACHE = os.path.join(ROOT, '.cache')
INPE = 'https://dataserver-coids.inpe.br/queimadas/queimadas/focos/csv/'
REF_SAT = 'AQUA_M-T'
FIRST_REF_YEAR = 2003
UA = {'User-Agent': 'alianca-incendios-zero-painel/1.0 (+https://github.com/ViniciusVerona/cartaincendiosfas)'}
# Extensão aproximada do bioma Amazônia (W,S,E,N), usada no pedido à FIRMS antes do recorte pelo polígono.
AMZ_BBOX = (-74.1, -16.7, -43.8, 5.4)
FIRMS_SOURCES = ['MODIS_NRT', 'VIIRS_SNPP_NRT', 'VIIRS_NOAA20_NRT']
# sensores mantidos (série longa, contínua e ativa) → primeiro ano completo
KEEP_SATS = {'AQUA_M-T': 2003, 'TERRA_M-M': 2001, 'NPP-375': 2012, 'NOAA-20': 2019}
MONITOR_API = 'https://plataforma.monitorfogo.mapbiomas.org/api'
MAPBIOMAS_MONTHLY_ZIP = 'https://brasil.mapbiomas.org/wp-content/uploads/sites/3/2026/12/MAPBIOMAS-BRAZIL-FIRE-MONTHLY_BURNED_AREAS-COLLECTION_5.1-MULTIPLE_TERRITORIES.zip'
MAPBIOMAS_STATS_PAGE = 'https://brasil.mapbiomas.org/en/estatisticas/'
BIOME_CANDIDATES = [
    ('TerraBrasilis/INPE', 'https://terrabrasilis.dpi.inpe.br/geoserver/ows?service=WFS&version=2.0.0&request=GetFeature&typeNames=prodes-amazon-nb:biome_border&outputFormat=application/json&srsName=EPSG:4326'),
    ('TerraBrasilis/INPE', 'https://terrabrasilis.dpi.inpe.br/geoserver/ows?service=WFS&version=2.0.0&request=GetFeature&typeNames=ams1:biome_border&outputFormat=application/json&srsName=EPSG:4326'),
    ('IBGE', 'https://geoservicos.ibge.gov.br/geoserver/ows?service=WFS&version=1.0.0&request=GetFeature&typeName=CREN:biomas_5000&outputFormat=application/json&srsName=EPSG:4326'),
]
UF = {'ACRE': 'AC', 'AMAZONAS': 'AM', 'AMAPA': 'AP', 'MARANHAO': 'MA', 'MATO GROSSO': 'MT', 'PARA': 'PA',
      'RONDONIA': 'RO', 'RORAIMA': 'RR', 'TOCANTINS': 'TO'}

NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date()
YEAR = TODAY.year


# ---------------------------------------------------------------- utilidades
def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def norm(s):
    s = unicodedata.normalize('NFKD', str(s)).encode('ascii', 'ignore').decode()
    return re.sub(r'\s+', ' ', s).strip().upper()


def is_amazon(v):
    return norm(v).startswith('AMAZONIA')


def path(name):
    return os.path.join(DATA, name)


def load(name, default=None):
    try:
        with open(path(name), encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def save(name, obj):
    os.makedirs(os.path.dirname(path(name)), exist_ok=True)
    tmp = path(name) + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path(name))


def get(url, stream=False, timeout=180, tries=4, **kw):
    last = None
    for i in range(tries):
        try:
            r = requests.get(url, headers=UA, timeout=timeout, stream=stream, **kw)
            if r.status_code == 404:
                r.raise_for_status()
            r.raise_for_status()
            return r
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                raise
            last = e
        except Exception as e:
            last = e
        time.sleep(5 * (i + 1))
    raise last


def head_sig(url):
    try:
        r = requests.head(url, headers=UA, timeout=60, allow_redirects=True)
        if r.status_code >= 400:
            return None
        return f"{r.headers.get('Last-Modified', '')}|{r.headers.get('Content-Length', '')}"
    except Exception:
        return None


def listing(sub):
    """Nomes de arquivos num diretório do servidor do INPE."""
    html = get(INPE + sub, timeout=60).text
    return sorted(set(re.findall(r'href="([^"?/]+\.(?:csv|zip))"', html)))


def download(url, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with get(url, stream=True, timeout=600) as r:
        with open(dest + '.part', 'wb') as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    os.replace(dest + '.part', dest)
    return dest


# ---------------------------------------------------------------- leitura dos CSV do INPE
def resolve_cols(header):
    low = [h.strip().lower() for h in header]
    def pick(*cands, contains=None):
        for c in cands:
            if c in low:
                return header[low.index(c)]
        if contains:
            for i, h in enumerate(low):
                if all(x in h for x in contains):
                    return header[i]
        return None
    return {
        'lat': pick('lat', 'latitude'),
        'lon': pick('lon', 'longitude', 'long'),
        'dt': pick('data_hora_gmt', 'datahora', 'data_pas', 'data_hora', 'data', contains=['data']),
        'sat': pick('satelite', 'satellite', contains=['satel']),
        'state': pick('estado', 'uf', 'state'),
        'biome': pick('bioma', 'biome'),
    }


def open_csv_source(file_path):
    """Retorna (stream de texto, nome) para .csv ou o primeiro .csv dentro de um .zip."""
    if file_path.endswith('.zip'):
        z = zipfile.ZipFile(file_path)
        names = [n for n in z.namelist() if n.lower().endswith('.csv')]
        if not names:
            raise RuntimeError(f'nenhum CSV em {file_path}')
        raw = z.read(names[0])
    else:
        with open(file_path, 'rb') as f:
            raw = f.read()
    for enc in ('utf-8-sig', 'latin-1'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('latin-1', errors='replace')


def iter_amazon(file_path, need=('dt', 'sat', 'state', 'lat', 'lon'), chunksize=400_000):
    """Lê um CSV de focos do INPE em blocos e devolve DataFrames só com focos do bioma Amazônia."""
    text = open_csv_source(file_path)
    first = text.split('\n', 1)[0]
    sep = ';' if first.count(';') > first.count(',') else ','
    header = next(csv.reader([first], delimiter=sep))
    cols = resolve_cols(header)
    if not cols['biome']:
        raise RuntimeError(f'coluna de bioma não encontrada em {os.path.basename(file_path)}: {header}')
    use = [cols['biome']] + [cols[k] for k in need if cols.get(k)]
    rename = {v: k for k, v in cols.items() if v}
    reader = pd.read_csv(io.StringIO(text), sep=sep, usecols=sorted(set(use)), dtype=str, chunksize=chunksize)
    cache = {}
    for chunk in reader:
        chunk = chunk.rename(columns=rename)
        b = chunk['biome'].fillna('')
        mask = b.map(lambda v: cache.setdefault(v, is_amazon(v)))
        sub = chunk[mask]
        if len(sub):
            if 'dt' in sub:
                sub = sub.assign(dt=pd.to_datetime(sub['dt'], errors='coerce', utc=True))
            yield sub
    del text


def uf_of(name):
    n = norm(name)
    if len(n) == 2 and n in UF.values():
        return n
    return UF.get(n, n.title() if n else '')


# ---------------------------------------------------------------- INPE: satélite de referência
def inpe_reference(backfill):
    """Série anual e mensal do satélite de referência (AQUA) no bioma Amazônia + estados no ano corrente."""
    hist = load('inpe_ref_history.json') if not backfill else None
    hist = hist or {'monthly': {}}
    closed = range(FIRST_REF_YEAR, YEAR)
    ref_files = set(listing('anual/Brasil_sat_ref/'))
    tmp = os.path.join(CACHE, 'inpe')
    for y in closed:
        if str(y) in hist['monthly'] and not backfill:
            continue
        name = f'focos_br_ref_{y}.zip'
        months = [0] * 12
        if name in ref_files:
            f = download(INPE + 'anual/Brasil_sat_ref/' + name, os.path.join(tmp, name))
            for df in iter_amazon(f, need=('dt',)):
                for m, n in df['dt'].dt.month.dropna().astype(int).value_counts().items():
                    months[m - 1] += int(n)
            os.remove(f)
        else:  # ano recém-fechado ainda sem arquivo anual: usa os mensais (filtrando o AQUA)
            for m in range(1, 13):
                for df in monthly_frames(y, m):
                    months[m - 1] += int((df['sat'] == REF_SAT).sum())
            hist.setdefault('from_monthly', []).append(y)
        hist['monthly'][str(y)] = months
        log('ref', y, sum(months))
        save('inpe_ref_history.json', hist)
    # ano corrente pelos arquivos mensais
    cur_months = [0] * 12
    states_cur, states_prev = {}, {}
    sat_cur = {}
    for m in range(1, TODAY.month + 1):
        for df in monthly_frames(YEAR, m):
            ref = df[df['sat'] == REF_SAT]
            cur_months[m - 1] += len(ref)
            for uf, n in ref['state'].map(uf_of).value_counts().items():
                states_cur[uf] = states_cur.get(uf, 0) + int(n)
            for s, n in df['sat'].value_counts().items():
                sat_cur[s] = sat_cur.get(s, 0) + int(n)
    # mesmo período do ano anterior (para comparação por estado)
    try:
        prev_name = f'focos_br_ref_{YEAR - 1}.zip'
        if prev_name in ref_files:
            f = download(INPE + 'anual/Brasil_sat_ref/' + prev_name, os.path.join(tmp, prev_name))
            frames = iter_amazon(f, need=('dt', 'state'))
        else:
            frames = (d[d['sat'] == REF_SAT] for m in range(1, TODAY.month + 1) for d in monthly_frames(YEAR - 1, m))
        limit = pd.Timestamp(dt.datetime(YEAR - 1, TODAY.month, min(TODAY.day, 28), 23, 59, tzinfo=dt.timezone.utc))
        for df in frames:
            d = df[df['dt'] <= limit]
            for uf, n in d['state'].map(uf_of).value_counts().items():
                states_prev[uf] = states_prev.get(uf, 0) + int(n)
    except Exception as e:
        log('aviso: estados ano anterior', e)
    monthly = dict(hist['monthly'])
    monthly[str(YEAR)] = cur_months
    years = sorted(int(y) for y in monthly)
    save('inpe_ref.json', {
        'satellite': REF_SAT, 'biome': 'Amazônia', 'current_year': YEAR, 'through': TODAY.isoformat(),
        'annual': {str(y): sum(monthly[str(y)]) for y in years},
        'monthly': monthly,
        'states_ytd': {'year': YEAR, 'through': TODAY.isoformat(), 'current': states_cur, 'previous_year_same_period': states_prev},
    })
    return sat_cur


_monthly_cache = {}


def monthly_frames(year, month):
    """Focos de todos os satélites, bioma Amazônia, de um mês (arquivo mensal do INPE). Usa cache por assinatura."""
    name = f'focos_mensal_br_{year}{month:02d}'
    files = _monthly_cache.setdefault('list', None) or listing('mensal/Brasil/')
    _monthly_cache['list'] = files
    fname = next((f for f in files if f.startswith(name)), None)
    if not fname:
        return []
    key = fname
    if key in _monthly_cache:
        return _monthly_cache[key]
    dest = os.path.join(CACHE, 'inpe', fname)
    download(INPE + 'mensal/Brasil/' + fname, dest)
    frames = list(iter_amazon(dest, need=('dt', 'sat', 'state')))
    os.remove(dest)
    _monthly_cache[key] = frames
    return frames


# ---------------------------------------------------------------- INPE: todos os satélites (série anual por satélite)
def inpe_all_sats(backfill, sat_cur):
    hist = load('inpe_sats_history.json') if not backfill else None
    hist = hist or {'by_year': {}}
    files = set(listing('anual/Brasil_todos_sats/'))
    tmp = os.path.join(CACHE, 'inpe')
    for y in range(1998, YEAR):
        name = f'focos_br_todos-sats_{y}.zip'
        if str(y) in hist['by_year'] and not backfill:
            continue
        counts = {}
        if name in files:
            f = download(INPE + 'anual/Brasil_todos_sats/' + name, os.path.join(tmp, name))
            for df in iter_amazon(f, need=('sat',)):
                for s, n in df['sat'].value_counts().items():
                    counts[s] = counts.get(s, 0) + int(n)
            os.remove(f)
        else:
            for m in range(1, 13):
                for df in monthly_frames(y, m):
                    for s, n in df['sat'].value_counts().items():
                        counts[s] = counts.get(s, 0) + int(n)
        hist['by_year'][str(y)] = counts
        log('todos-sats', y, sum(counts.values()))
        save('inpe_sats_history.json', hist)
    by_year = dict(hist['by_year'])
    by_year[str(YEAR)] = sat_cur
    sats = sorted({s for v in by_year.values() for s in v})
    save('inpe_sats.json', {
        'biome': 'Amazônia', 'current_year': YEAR, 'through': TODAY.isoformat(),
        'first_complete_year': KEEP_SATS,
        'satellites': {s: {y: by_year[y].get(s, 0) for y in sorted(by_year) if by_year[y].get(s) and int(y) >= KEEP_SATS[s]}
                       for s in sats if s in KEEP_SATS},
    })


# ---------------------------------------------------------------- INPE: focos das últimas 72 h (mapa)
def inpe_recent():
    files = set(listing('diario/Brasil/'))
    pts = []
    since = NOW - dt.timedelta(hours=72)
    for d in range(0, 4):
        day = TODAY - dt.timedelta(days=d)
        name = f'focos_diario_br_{day:%Y%m%d}.csv'
        if name not in files:
            continue
        dest = download(INPE + 'diario/Brasil/' + name, os.path.join(CACHE, 'inpe', name))
        for df in iter_amazon(dest, need=('dt', 'sat', 'lat', 'lon')):
            df = df[df['dt'] >= pd.Timestamp(since)]
            df = df[df['sat'].isin(list(KEEP_SATS))]
            for r in df.itertuples(index=False):
                try:
                    pts.append([round(float(r.lat), 3), round(float(r.lon), 3), r.sat, 'INPE', r.dt.strftime('%Y-%m-%dT%H:%MZ')])
                except Exception:
                    pass
        os.remove(dest)
    return pts


# ---------------------------------------------------------------- limite do bioma
def biome_polygon():
    gj = load('amazonia_bioma.geojson')
    if gj and gj.get('features'):
        return gj
    for label, url in BIOME_CANDIDATES:
        try:
            data = get(url, timeout=300, tries=2).json()
            feats = data.get('features') or []
            if len(feats) > 1:
                feats = [f for f in feats if 'AMAZ' in norm(json.dumps(f.get('properties', {}), ensure_ascii=False))]
            polys = []
            for f in feats:
                g = f['geometry']
                if g['type'] == 'Polygon':
                    polys.append(g['coordinates'])
                elif g['type'] == 'MultiPolygon':
                    polys.extend(g['coordinates'])
            if not polys:
                continue
            simp = []
            for poly in polys:
                rings = [douglas_peucker(r, 0.02) for r in poly]
                rings = [r for r in rings if len(r) >= 4]
                if rings and ring_area(rings[0]) > 0.05:
                    simp.append([[[round(x, 3), round(y, 3)] for x, y in r] for r in rings])
            gj = {'type': 'FeatureCollection', 'features': [{'type': 'Feature', 'properties': {'name': 'Bioma Amazônia', 'source': label, 'url': url.split('?')[0], 'simplified_deg': 0.02},
                                                           'geometry': {'type': 'MultiPolygon', 'coordinates': simp}}]}
            save('amazonia_bioma.geojson', gj)
            log('bioma', label, sum(len(r) for p in simp for r in p), 'vértices')
            return gj
        except Exception as e:
            log('aviso: limite do bioma', label, e)
    return None


def douglas_peucker(pts, tol):
    pts = [tuple(p[:2]) for p in pts]
    if len(pts) < 3:
        return pts
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        a, b = stack.pop()
        ax, ay = pts[a]; bx, by = pts[b]
        dx, dy = bx - ax, by - ay
        norm2 = dx * dx + dy * dy
        best, idx = -1, None
        for i in range(a + 1, b):
            px, py = pts[i]
            if norm2 == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                d = abs(dy * px - dx * py + bx * ay - by * ax) / math.sqrt(norm2)
            if d > best:
                best, idx = d, i
        if idx is not None and best > tol:
            keep[idx] = True
            stack += [(a, idx), (idx, b)]
    return [p for p, k in zip(pts, keep) if k]


def ring_area(r):
    return abs(sum(r[i][0] * r[i + 1][1] - r[i + 1][0] * r[i][1] for i in range(len(r) - 1))) / 2


def make_pip(gj):
    polys = []
    for f in gj['features']:
        g = f['geometry']
        for poly in (g['coordinates'] if g['type'] == 'MultiPolygon' else [g['coordinates']]):
            xs = [p[0] for p in poly[0]]; ys = [p[1] for p in poly[0]]
            polys.append(((min(xs), min(ys), max(xs), max(ys)), poly))

    def inside_ring(x, y, ring):
        c = False
        j = len(ring) - 1
        for i in range(len(ring)):
            xi, yi = ring[i][0], ring[i][1]; xj, yj = ring[j][0], ring[j][1]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
                c = not c
            j = i
        return c

    def pip(x, y):
        for (x0, y0, x1, y1), poly in polys:
            if x0 <= x <= x1 and y0 <= y <= y1 and inside_ring(x, y, poly[0]) and not any(inside_ring(x, y, h) for h in poly[1:]):
                return True
        return False
    return pip


# ---------------------------------------------------------------- NASA FIRMS
def firms(pip):
    key = os.environ.get('FIRMS_MAP_KEY', '').strip()
    if not key:
        raise RuntimeError('FIRMS_MAP_KEY não definido (segredo do GitHub Actions)')
    bbox = ','.join(str(v) for v in AMZ_BBOX)
    days = 3
    pts, daily = [], {}
    for src in FIRMS_SOURCES:
        url = f'https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/{src}/{bbox}/{days}'
        txt = get(url, timeout=180).text
        if not txt.lstrip('\ufeff').lower().startswith('latitude'):
            log('aviso: FIRMS resposta inesperada', src, repr(txt[:200]))
            continue
        df = pd.read_csv(io.StringIO(txt), dtype=str)
        df.columns = [str(c).strip().lstrip('\ufeff').lower() for c in df.columns]
        if 'acq_date' not in df.columns or 'latitude' not in df.columns:
            log('aviso: FIRMS', src, 'colunas inesperadas', list(df.columns)[:20], 'início:', txt[:200].replace('\n', ' | '))
            continue
        lat = df['latitude'].astype(float); lon = df['longitude'].astype(float)
        mask = [pip(x, y) for x, y in zip(lon, lat)] if pip else [True] * len(df)
        df = df[pd.Series(mask, index=df.index).astype(bool)]
        label = {'MODIS_NRT': 'MODIS (Aqua/Terra)', 'VIIRS_SNPP_NRT': 'VIIRS S-NPP', 'VIIRS_NOAA20_NRT': 'VIIRS NOAA-20', 'VIIRS_NOAA21_NRT': 'VIIRS NOAA-21'}[src]
        cnt = df['acq_date'].value_counts().to_dict()
        daily[label] = {k: int(v) for k, v in sorted(cnt.items())}
        for r in df.itertuples(index=False):
            t = str(r.acq_time).zfill(4)
            pts.append([round(float(r.latitude), 3), round(float(r.longitude), 3), label, 'FIRMS', f'{r.acq_date}T{t[:2]}:{t[2:]}Z'])
        log('FIRMS', src, len(df))
    if not daily:
        raise RuntimeError('nenhuma fonte FIRMS retornou dados válidos (ver log)')
    since = (NOW - dt.timedelta(hours=72)).strftime('%Y-%m-%dT%H:%MZ')
    pts = [p for p in pts if p[4] >= since]
    save('firms.json', {'biome': 'Amazônia', 'clipped_to_biome': bool(pip), 'days': days, 'daily_by_sensor': daily, 'bbox': AMZ_BBOX})
    return pts


# ---------------------------------------------------------------- MapBiomas Fogo
def mapbiomas():
    url = MAPBIOMAS_MONTHLY_ZIP
    try:  # procura a versão mais recente do arquivo na página de estatísticas
        html = get(MAPBIOMAS_STATS_PAGE, timeout=60).text
        found = re.findall(r'https://[^"\']+FIRE-MONTHLY_BURNED_AREAS[^"\']+\.zip', html)
        if found:
            url = found[0]
    except Exception as e:
        log('aviso: página MapBiomas', e)
    dest = download(url, os.path.join(CACHE, 'mapbiomas.zip'))
    log('MapBiomas url', url, 'bytes', os.path.getsize(dest))
    z = zipfile.ZipFile(dest)
    log('MapBiomas arquivos no zip:', z.namelist()[:50])
    annual, monthly = {}, {}
    entries = [(n, z.read(n)) for n in z.namelist()]
    for n, raw in list(entries):  # zips aninhados
        if n.lower().endswith('.zip'):
            zz = zipfile.ZipFile(io.BytesIO(raw))
            log('MapBiomas zip interno', n, zz.namelist()[:50])
            entries += [(n + '/' + m, zz.read(m)) for m in zz.namelist()]
    for name, raw in entries:
        low = name.lower()
        if low.endswith('.parquet'):
            frames = [pd.read_parquet(io.BytesIO(raw))]
            for df in frames:
                log('MapBiomas tabela', name, 'colunas:', [str(c) for c in df.columns][:40]); parse_mapbiomas_table(df, annual, monthly)
            continue
        if not low.endswith(('.csv', '.xlsx', '.xls', '.xlsm')):
            continue
        if 'BIOME' not in name.upper():  # só a tabela por bioma (as outras são grandes e não usadas)
            continue
        if low.endswith(('.xlsx', '.xls', '.xlsm')):
            sheets = pd.read_excel(io.BytesIO(raw), sheet_name=None, dtype=object, engine='openpyxl' if not low.endswith('.xls') else None)
            log('MapBiomas abas', name, list(sheets.keys()))
            frames = list(sheets.values())
        else:
            frames = [pd.read_csv(io.BytesIO(raw), sep=None, engine='python', dtype=object, encoding='utf-8-sig')]
        for df in frames:
            log('MapBiomas tabela', name, 'colunas:', [str(c) for c in df.columns][:40])
            try:
                log('MapBiomas amostra:', df.head(3).to_dict(orient='records'))
            except Exception:
                pass
            parse_mapbiomas_table(df, annual, monthly)
    os.remove(dest)
    if not annual and not monthly:
        raise RuntimeError('não foi possível identificar o bioma Amazônia nas tabelas do MapBiomas')
    if not annual:
        for y, ms in monthly.items():
            annual[y] = sum(v for v in ms if v)
    m = re.search(r'COLLECTION_([\d.]+)', url)
    save('mapbiomas.json', {'biome': 'Amazônia', 'unit': 'ha', 'collection': m.group(1) if m else None, 'source_url': url,
                            'annual': {k: round(v) for k, v in sorted(annual.items())},
                            'monthly': {k: [round(x) if x else 0 for x in v] for k, v in sorted(monthly.items())}})


def _monitor_monthly(js, year):
    """Extrai {mês: ha} de qualquer lista de dicts com month/areaHa (formato da API do Monitor do Fogo)."""
    out = {}
    def walk(o):
        if isinstance(o, list):
            for it in o:
                if isinstance(it, dict) and 'month' in it and any(k in it for k in ('areaHa', 'area', 'value')):
                    if str(it.get('year', year)) != str(year):
                        continue
                    a = it.get('areaHa', it.get('area', it.get('value')))
                    try:
                        out[int(it['month'])] = out.get(int(it['month']), 0.0) + float(a or 0)
                    except Exception:
                        pass
                else:
                    walk(it)
        elif isinstance(o, dict):
            for k, v in o.items():
                if k in ('landCover', 'ranking'):
                    continue
                walk(v)
    walk(js)
    return out


def mapbiomas_monitor():
    """MapBiomas Monitor do Fogo (mensal, Sentinel-2/Landsat): anos ainda não cobertos pela Coleção (ex.: 2026)."""
    col = load('mapbiomas.json', {}) or {}
    last = max([int(y) for y in col.get('annual', {})] or [YEAR - 1])
    annual, monthly, check = {}, {}, {}
    for y in range(last + 1, YEAR + 1):
        mend = 12 if y < YEAR else TODAY.month
        urls = [f'{MONITOR_API}/territories/biome/1/statistics?year={y}&monthStart=1&monthEnd={mend}&grouping=biome',
                f'{MONITOR_API}/territories/biome/1/statistics?year={y}&monthStart=1&monthEnd={mend}&grouping=biome&landCover=false',
                f'{MONITOR_API}/statistics/time-series/biome/1/biome?monthStart=1&monthEnd=12']
        got = {}
        for u in urls:
            try:
                r = get(u, timeout=90, tries=2)
                js = r.json()
                got = _monitor_monthly(js, y)
                prev = _monitor_monthly(js, last)
                if prev:
                    check[str(last)] = round(sum(prev.values()))
                log('Monitor do Fogo', u, '→', got if got else ('sem meses; amostra: ' + r.text[:400]))
                if got:
                    break
            except Exception as e:
                log('aviso: Monitor do Fogo', u, e)
        if not got:
            raise RuntimeError(f'Monitor do Fogo sem dados para {y}')
        ms = [round(got.get(m, 0.0)) for m in range(1, 13)]
        monthly[str(y)] = ms
        annual[str(y)] = sum(ms)
    ly = max(monthly) if monthly else str(YEAR)
    lm = max([i + 1 for i, v in enumerate(monthly.get(ly, [])) if v] or [1])
    through = (dt.date(int(ly), lm, 28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    through = through.isoformat()
    save('mapbiomas_monitor.json', {'biome': 'Amazônia', 'unit': 'ha', 'source': 'MapBiomas Monitor do Fogo',
                                    'source_url': 'https://plataforma.monitorfogo.mapbiomas.org/', 'preliminary': True,
                                    'through': through, 'annual': annual, 'monthly': monthly,
                                    'monitor_vs_colecao': {y: {'monitor': v, 'colecao': col.get('annual', {}).get(y)} for y, v in check.items()}})


def parse_mapbiomas_table(df, annual, monthly):
    """Heurística tolerante ao formato (longo ou largo) das tabelas de 'múltiplos territórios'."""
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    # formato da Coleção 5.x: CATEGORY_NAME, TERRITORY_NAME, CLASS_ID (mês 1–12), CLASS_NAME, y1985..yAAAA (ha)
    ycols = [c for c in df.columns if re.fullmatch(r'y\d{4}', c)]
    if ycols and 'TERRITORY_NAME' in df.columns and 'CLASS_ID' in df.columns:
        r = df[df['TERRITORY_NAME'].astype(str).map(norm).isin(['AMAZONIA', 'AMAZON'])]
        if 'CATEGORY_NAME' in df.columns:
            r = r[r['CATEGORY_NAME'].astype(str).map(norm).str.contains('BIOM')]
        for _, row in r.iterrows():
            m = pd.to_numeric(row['CLASS_ID'], errors='coerce')
            if pd.isna(m) or not 1 <= int(m) <= 12:
                continue
            for c in ycols:
                v = pd.to_numeric(row[c], errors='coerce')
                if pd.notna(v):
                    monthly.setdefault(c[1:], [0.0] * 12)[int(m) - 1] += float(v)
        return
    low = {c: norm(c) for c in df.columns}
    # linhas do bioma Amazônia: alguma coluna de texto com 'Amazônia' e outra indicando o recorte 'bioma'
    text_cols = [c for c in df.columns if not pd.api.types.is_numeric_dtype(df[c])]
    amz_col = None
    for c in text_cols:
        vals = df[c].dropna().astype(str).map(norm)
        if vals.isin(['AMAZONIA', 'AMAZON']).any():
            amz_col = c
            break
    if not amz_col:
        return
    rows = df[df[amz_col].astype(str).map(norm).isin(['AMAZONIA', 'AMAZON'])]
    cat_cols = [c for c in text_cols if c != amz_col and rows[c].astype(str).map(norm).str.contains('BIOM').any()]
    if cat_cols:
        rows = rows[rows[cat_cols[0]].astype(str).map(norm).str.contains('BIOM')]
    if rows.empty:
        return
    year_col = next((c for c in df.columns if low[c] in ('YEAR', 'ANO', 'YEARS')), None)
    month_col = next((c for c in df.columns if low[c] in ('MONTH', 'MES')), None)
    area_col = next((c for c in df.columns if low[c] in ('AREA', 'AREA_HA', 'VALUE', 'VALOR', 'BURNED_AREA', 'AREA QUEIMADA', 'AREA_QUEIMADA')), None)
    wide_y = [c for c in df.columns if re.fullmatch(r'\d{4}', c)]
    wide_ym = [c for c in df.columns if re.fullmatch(r'\d{4}[-_/]?\d{1,2}', c)]
    num = lambda v: pd.to_numeric(v, errors='coerce')
    if year_col and area_col:
        r = rows.assign(_y=num(rows[year_col]), _a=num(rows[area_col])).dropna(subset=['_y', '_a'])
        if month_col:
            r = r.assign(_m=num(r[month_col]))
            for (y, m), a in r.groupby(['_y', '_m'])['_a'].sum().items():
                if 1 <= m <= 12:
                    monthly.setdefault(str(int(y)), [0.0] * 12)[int(m) - 1] += float(a)
        else:
            for y, a in r.groupby('_y')['_a'].sum().items():
                annual[str(int(y))] = annual.get(str(int(y)), 0.0) + float(a)
    elif wide_ym:
        for c in wide_ym:
            y, m = re.match(r'(\d{4})[-_/]?(\d{1,2})', c).groups()
            monthly.setdefault(y, [0.0] * 12)[int(m) - 1] += float(num(rows[c]).sum())
    elif wide_y:
        for c in wide_y:
            annual[c] = annual.get(c, 0.0) + float(num(rows[c]).sum())


# ---------------------------------------------------------------- Territórios (estados, municípios, TIs, UCs)
UFS_AMZ = ['AC', 'AM', 'AP', 'PA', 'RO', 'RR', 'MT', 'MA', 'TO']
IBGE_API = 'https://servicodados.ibge.gov.br/api'
CRS84 = 'urn:ogc:def:crs:OGC::CRS84'
WFS_TERR = {
    'tis': ('FUNAI (CMR)', 'https://cmr.funai.gov.br/geoserver/ows', 'CMR-PUBLICO:lim_terra_indigena_a'),
    'ucs': ('MMA (CNUC)', 'https://geoservicos.inde.gov.br/geoserver/MMA/ows', 'MMA:cnuc_26_07_31'),
}
NAME_KEYS = {'tis': ['terrai_nom', 'terra_indigena', 'nome', 'no_ti', 'name'],
             'ucs': ['nome_uc', 'nome', 'no_uc', 'nm_uc', 'name']}
EXTRA_KEYS = {'tis': ['no_grupo_etnico', 'ds_fase_ti', 'sg_uf'],
              'ucs': ['categoria', 'esfera', 'grupo', 'uf']}


def _wfs_all(url, layer, bbox, page=1000, max_pages=40):
    feats = []
    for i in range(max_pages):
        params = {'service': 'WFS', 'version': '2.0.0', 'request': 'GetFeature', 'typeNames': layer,
                  'outputFormat': 'application/json', 'srsName': CRS84, 'count': page, 'startIndex': i * page,
                  'bbox': ','.join(str(v) for v in bbox) + ',' + CRS84}
        r = get(url, params=params, timeout=300, tries=3)
        doc = r.json()
        batch = doc.get('features') or []
        feats += batch
        if len(batch) < page:
            break
    return feats


def _pick(props, keys):
    low = {k.lower(): v for k, v in props.items()}
    for k in keys:
        if k in low and low[k] not in (None, ''):
            return str(low[k]).strip()
    for k, v in low.items():
        if 'nom' in k and v:
            return str(v).strip()
    return ''


def _prep_geoms(features, biome, simplify, keep_props):
    from shapely.geometry import shape, mapping
    from shapely import set_precision
    out = []
    for f in features:
        try:
            g = shape(f['geometry'])
            if not g.is_valid:
                g = g.buffer(0)
            if g.is_empty or (biome is not None and not g.intersects(biome)):
                continue
            g2 = set_precision(g.simplify(simplify, preserve_topology=True), 0.001)
            if g2.is_empty:
                continue
            out.append({'type': 'Feature', 'properties': keep_props(f.get('properties') or {}), 'geometry': mapping(g2)})
        except Exception as e:
            log('aviso: geometria descartada', e)
    return out


def territorios(points, gj_biome):
    from shapely.geometry import shape, Point
    from shapely.strtree import STRtree
    os.makedirs(path('territorios'), exist_ok=True)
    biome = None
    if gj_biome:
        from shapely.ops import unary_union
        biome = unary_union([shape(f['geometry']) for f in gj_biome['features']]).buffer(0)
    bbox = list(AMZ_BBOX)
    status = {}
    def fresh(name, days=7):
        f = path(f'territorios/{name}.geojson')
        return os.path.exists(f) and (time.time() - os.path.getmtime(f)) < days * 86400 and os.path.getsize(f) > 200
    # estados e municípios (IBGE)
    if not (fresh('estados') and fresh('municipios')):
        est, mun = [], []
        for uf in UFS_AMZ:
            try:
                nome_uf = get(f'{IBGE_API}/v1/localidades/estados/{uf}', timeout=60).json().get('nome', uf)
                e = get(f'{IBGE_API}/v4/malhas/estados/{uf}', params={'qualidade': 'minima', 'formato': 'application/vnd.geo+json'}, timeout=120).json()
                est += _prep_geoms(e.get('features', []), None, 0.01, lambda p, uf=uf, n=nome_uf: {'id': uf, 'nome': n, 'uf': uf})
                nomes = {str(m['id']): m['nome'] for m in get(f'{IBGE_API}/v1/localidades/estados/{uf}/municipios', timeout=60).json()}
                m = get(f'{IBGE_API}/v4/malhas/estados/{uf}', params={'intrarregiao': 'municipio', 'qualidade': 'minima', 'formato': 'application/vnd.geo+json'}, timeout=180).json()
                mun += _prep_geoms(m.get('features', []), biome, 0.005, lambda p, uf=uf: {'id': str(p.get('codarea', '')), 'nome': nomes.get(str(p.get('codarea', '')), str(p.get('codarea', ''))), 'uf': uf})
                log('IBGE', uf, 'municípios no bioma', sum(1 for x in mun if x['properties']['uf'] == uf))
            except Exception as ex:
                log('aviso: IBGE', uf, ex)
        if est:
            save('territorios/estados.geojson', {'type': 'FeatureCollection', 'features': est})
        if mun:
            save('territorios/municipios.geojson', {'type': 'FeatureCollection', 'features': mun})
        status['ibge'] = f'{len(est)} estados, {len(mun)} municípios'
    for key, (label, url, layer) in WFS_TERR.items():
        if fresh(key):
            continue
        try:
            feats = _wfs_all(url, layer, bbox)
            log(label, layer, 'feições recebidas', len(feats), 'campos:', list((feats[0].get('properties') or {}).keys())[:25] if feats else [])
            kp = lambda p, key=key: {'id': str(p.get('id') or p.get('gid') or p.get('co_funai') or p.get('terrai_cod') or p.get('cd_cnuc') or ''), 'nome': _pick(p, NAME_KEYS[key]),
                                     **{k: str(v) for k, v in p.items() if k.lower() in EXTRA_KEYS[key] and v not in (None, '')}}
            out = _prep_geoms(feats, biome, 0.003, kp)
            if out:
                save(f'territorios/{key}.geojson', {'type': 'FeatureCollection', 'features': out, 'source': label, 'layer': layer})
            status[key] = f'{len(out)} no bioma'
        except Exception as ex:
            log('aviso:', label, ex)
            status[key] = f'erro: {ex}'[:200]
    # contagem de focos das últimas 72 h por território
    pts = [(Point(p[1], p[0]), p[3]) for p in (points or [])]
    for name in ['estados', 'municipios', 'tis', 'ucs']:
        f = path(f'territorios/{name}.geojson')
        if not os.path.exists(f):
            continue
        doc = json.load(open(f, encoding='utf-8'))
        geoms = [shape(x['geometry']) for x in doc['features']]
        tree = STRtree(geoms)
        counts = [{'INPE': 0, 'FIRMS': 0} for _ in geoms]
        for pt, src in pts:
            for idx in tree.query(pt, predicate='intersects'):
                counts[int(idx)][src] = counts[int(idx)].get(src, 0) + 1
        for x, c in zip(doc['features'], counts):
            x['properties']['focos72h'] = c
        doc['generated'] = NOW.isoformat(timespec='minutes')
        save(f'territorios/{name}.geojson', doc)
    if not any(os.path.exists(path(f'territorios/{n}.geojson')) for n in ['estados', 'municipios', 'tis', 'ucs']):
        raise RuntimeError('nenhuma camada territorial obtida')
    return status


# ---------------------------------------------------------------- execução
def run(name, meta, fn, *a):
    t0 = time.time()
    try:
        out = fn(*a)
        meta['sources'][name] = {'status': 'ok', 'updated': NOW.isoformat(timespec='minutes'), 'seconds': round(time.time() - t0)}
        return out
    except Exception as e:
        traceback.print_exc()
        prev = meta['sources'].get(name, {})
        meta['sources'][name] = {'status': 'erro', 'error': str(e)[:300], 'last_ok': prev.get('updated') if prev.get('status') == 'ok' else prev.get('last_ok')}
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--backfill', action='store_true')
    args = ap.parse_args()
    os.makedirs(CACHE, exist_ok=True)
    meta = load('meta.json', {}) or {}
    meta.pop('sample', None)
    meta.setdefault('sources', {})
    backfill = args.backfill or not os.path.exists(path('inpe_ref_history.json'))
    sat_cur = run('inpe_referencia', meta, inpe_reference, backfill)
    if sat_cur is not None:
        run('inpe_todos_satelites', meta, inpe_all_sats, args.backfill or not os.path.exists(path('inpe_sats_history.json')), sat_cur)
    gj = run('limite_bioma', meta, biome_polygon)
    pip = make_pip(gj) if gj else None
    inpe_pts = run('inpe_72h', meta, inpe_recent)
    firms_pts = run('nasa_firms', meta, firms, pip)
    if inpe_pts is not None or firms_pts is not None:
        old = load('recent_points.json', {}) or {}
        keep_old = lambda src: [p for p in old.get('points', []) if p[3] == src]
        pts = (inpe_pts if inpe_pts is not None else keep_old('INPE')) + (firms_pts if firms_pts is not None else keep_old('FIRMS'))
        save('recent_points.json', {'window_hours': 72, 'generated': NOW.isoformat(timespec='minutes'),
                                    'fields': ['lat', 'lon', 'sensor', 'fonte', 'utc'], 'points': pts[:40000]})
        run('territorios', meta, territorios, pts, gj)
    run('mapbiomas', meta, mapbiomas)
    run('mapbiomas_monitor', meta, mapbiomas_monitor)
    meta['generated'] = NOW.isoformat(timespec='minutes')
    meta['sample'] = False
    save('meta.json', meta)
    errors = [k for k, v in meta['sources'].items() if v.get('status') != 'ok']
    log('fontes com erro:', errors or 'nenhuma')


if __name__ == '__main__':
    main()
