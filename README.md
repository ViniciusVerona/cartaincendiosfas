# Aliança Incêndios Florestais Zero na Amazônia

Página da carta aberta ao Presidente Lula, governadores e parlamentares eleitos (10 dez 2026). Autores principais: Virgílio Viana (FAS) e Paulo Artaxo (USP).

Site estático: `index.html` + `assets/`. Publicado via GitHub Pages (branch `main`, pasta raiz).

## Painel de dados (`painel/`)

Painel interativo só para o bioma Amazônia: focos de calor por sensor (INPE e NASA FIRMS), série histórica do satélite de referência, área queimada (MapBiomas Fogo) e fumaça (PM2,5, CAMS via Open-Meteo, consultado ao vivo no navegador).

- `scripts/update_data.py` baixa e agrega os dados em `data/*.json`; roda no GitHub Actions (`.github/workflows/update-data.yml`), duas vezes por dia.
- A chave da NASA FIRMS fica no segredo `FIRMS_MAP_KEY` do repositório (Settings → Secrets and variables → Actions). Nunca a coloque no código.
- Primeira execução: Actions → "Atualizar dados do painel" → Run workflow (marque `backfill` para montar as séries históricas).
- `scripts/make_sample_data.py` gera dados de exemplo fictícios (marcados com `"sample": true`), só para testar o layout.
