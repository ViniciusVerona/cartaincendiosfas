#!/usr/bin/env python3
"""Gera DADOS DE EXEMPLO (fictícios) para testar o painel antes da primeira execução do GitHub Actions.
Todos os arquivos saem com "sample": true e o painel mostra o aviso "dados de exemplo".
Não use para nenhuma análise."""
import json, os, random, datetime as dt
random.seed(7)
D = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')
os.makedirs(D, exist_ok=True)
today = dt.date(2026, 12, 11)
Y = today.year
def save(n, o):
    o['sample'] = True
    json.dump(o, open(os.path.join(D, n), 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
season = [0.02, 0.015, 0.015, 0.012, 0.03, 0.06, 0.12, 0.25, 0.25, 0.12, 0.06, 0.03]
monthly = {}
for y in range(2003, Y + 1):
    tot = random.randint(40000, 160000)
    ms = [int(tot * s * random.uniform(0.7, 1.3)) for s in season]
    if y == Y:
        ms = ms[:today.month] + [0] * (12 - today.month)
    monthly[str(y)] = ms
ufs = ['PA', 'MT', 'AM', 'RO', 'AC', 'MA', 'RR', 'TO', 'AP']
save('inpe_ref.json', {'satellite': 'AQUA_M-T', 'biome': 'Amazônia', 'current_year': Y, 'through': today.isoformat(),
    'annual': {k: sum(v) for k, v in monthly.items()}, 'monthly': monthly,
    'states_ytd': {'year': Y, 'through': today.isoformat(),
        'current': {u: random.randint(500, 30000) for u in ufs}, 'previous_year_same_period': {u: random.randint(500, 30000) for u in ufs}}})
sats = {'AQUA_M-T': (2003, 1), 'TERRA_M-T': (2003, 0.8), 'NPP-375': (2012, 4.5), 'NOAA-20': (2018, 4.2), 'NOAA-21': (2023, 4.0), 'GOES-16': (2017, 2.5), 'METOP-B': (2013, 1.4)}
save('inpe_sats.json', {'biome': 'Amazônia', 'current_year': Y, 'through': today.isoformat(),
    'satellites': {s: {str(y): int(sum(monthly[str(y)]) * f * random.uniform(0.85, 1.15)) for y in range(max(a, 2003), Y + 1)} for s, (a, f) in sats.items()}})
pts = []
now = dt.datetime(2026, 12, 11, 15, 0)
for _ in range(1500):
    sensor, src = random.choice([('AQUA_M-T', 'INPE'), ('NPP-375', 'INPE'), ('NOAA-20', 'INPE'), ('GOES-16', 'INPE'), ('VIIRS S-NPP', 'FIRMS'), ('VIIRS NOAA-21', 'FIRMS'), ('MODIS (Aqua/Terra)', 'FIRMS')])
    t = now - dt.timedelta(minutes=random.randint(0, 72 * 60))
    pts.append([round(random.uniform(-12, -1), 3), round(random.uniform(-68, -47), 3), sensor, src, t.strftime('%Y-%m-%dT%H:%MZ')])
save('recent_points.json', {'window_hours': 72, 'generated': now.isoformat(timespec='minutes'), 'fields': ['lat', 'lon', 'sensor', 'fonte', 'utc'], 'points': pts})
days = [(today - dt.timedelta(days=i)).isoformat() for i in (2, 1, 0)]
save('firms.json', {'biome': 'Amazônia', 'clipped_to_biome': False, 'days': 3,
    'daily_by_sensor': {s: {d: random.randint(50, 900) for d in days} for s in ['MODIS (Aqua/Terra)', 'VIIRS S-NPP', 'VIIRS NOAA-20', 'VIIRS NOAA-21']}})
mb = {str(y): random.randint(3_000_000, 12_000_000) for y in range(1985, 2026)}
save('mapbiomas.json', {'biome': 'Amazônia', 'unit': 'ha', 'collection': '5.1', 'source_url': None, 'annual': mb, 'monthly': {}})
save('meta.json', {'generated': now.isoformat(timespec='minutes'), 'sources': {k: {'status': 'exemplo'} for k in
    ['inpe_referencia', 'inpe_todos_satelites', 'limite_bioma', 'inpe_72h', 'nasa_firms', 'mapbiomas']}})
print('dados de exemplo gerados em', D)
