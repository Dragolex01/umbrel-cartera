# umbrel-cartera

Community app store para umbrelOS. Contiene una sola app: **Cartera**, un panel
personal de inversión que calcula todo desde tu propio histórico de operaciones.

## Instalar en Umbrel

1. App Store → menú (⋯) → **Community App Stores** → añadir
   `https://github.com/Dragolex01/umbrel-cartera`
2. Instalar **Cartera** (puerto 5099).
3. Al abrirla por primera vez pide la URL del MCP de Wealthfolio y el token
   (`wfp_…`). Con eso importa el histórico una vez y a partir de ahí calcula sola.
   Opcionalmente se le puede pasar un `plan.json` con las zonas de compra.
4. Se abre en `http://umbrel.local:5099` y, desde fuera, por Tailscale.

## Qué calcula

- **Posiciones** por activo y cuenta, coste en EUR por **FIFO con el tipo de
  cambio del día de cada compra**, P&L latente.
- **Patrimonio**: por cuenta, por clase de activo y por divisa.
- **Plan**: objetivos por sector y zonas de compra, con distancia al techo.
- **Movimientos**: histórico completo con filtros por cuenta, tipo y texto.
- **Fiscal**: plusvalías y minusvalías realizadas del año y dividendos cobrados.
- Precios de Yahoo (acciones/ETF) y CoinGecko (cripto), caché de 5 minutos.

Los datos personales **no van en el repositorio**: se guardan en el volumen de la
app (`${APP_DATA_DIR}/data`) y el token solo dentro de ese volumen.

## Publicar una versión nueva

```bash
# subir el número de versión en dragolex-cartera/umbrel-app.yml y en dragolex-cartera/docker-compose.yml
git commit -am "v1.0.1"
git push
git tag v1.0.1 && git push --tags     # esto dispara el build en GHCR
```

## Estructura

```
umbrel-app-store.yml        # id del store
dragolex-cartera/
  umbrel-app.yml            # metadatos de la app
  docker-compose.yml        # imagen + proxy de Umbrel
  Dockerfile
  app.py                    # FastAPI: precios, payload, importación
  portfolio.py              # motor FIFO + FX histórico sobre el ledger
  static/index.html         # interfaz (4 pestañas)
  data/                     # volumen (vacío en el repo)
.github/workflows/build.yml # build y push a ghcr.io
```

## Aviso

Es una app de uso personal, no un producto. No da asesoramiento fiscal: el
resultado que muestra es informativo y hay que contrastarlo al declarar.
