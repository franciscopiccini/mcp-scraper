# Análisis de mejoras — mcp-scraper

Análisis de `scraper_server.py` (703 líneas) y `url_ops.py` (279 líneas).
Cada hallazgo está anclado a una línea y, donde aplica, verificado contra fuente primaria
(doc oficial de Cloudflare crawl endpoint, SDK de MCP Python).

Ordenado por severidad: **bugs → eficiencia → robustez → pulido**.

---

## 🔴 Bugs (rompen funcionalidad real)

### 1. Fallback de Cloudflare — ELIMINADO (decisión: el server debe ser gratuito salvo proxy)
**Estado: resuelto quitando Cloudflare por completo.** El análisis original había detectado que el
fallback estaba doblemente roto (`render: False` no ejecuta JS → inútil para SPAs; y el status
`"complete"` nunca matcheaba el `"completed"` real de la API → timeout de 120s). La corrección
natural era `render: True`, pero eso se **factura** bajo Browser Run pricing
(verificado en la doc oficial: *"Crawls that use `render: true` use a headless browser and are
billed under typical Browser Run pricing"*).

Dado el requisito de negocio — **el MCP debe ser gratuito salvo el proxy** — Cloudflare se eliminó
entero (config, `_cloudflare_crawl_markdown`, `_cf_extract_markdown`, `_needs_fallback`,
`_with_cf_fallback`). La red de seguridad para sitios difíciles pasa a ser **solo el proxy
residencial Oxylabs**, que es la única dependencia paga permitida.

**Nuevo comportamiento del fallback (gratis-salvo-proxy):**
- `_fetch` ya reintenta vía proxy ante 403/429/451/503.
- Se agregó reintento por proxy cuando un 200 devuelve contenido pobre (<200 chars) — caso
  soft-block / geo-wall. El reintento saltea el cache (si no, leería la copia pobre).
- **Fuera de alcance explícito:** SPAs/JS client-side que no exponen contenido en el HTML inicial.
  Sin headless browser, no hay forma gratuita de renderizarlas. Documentado en el header del módulo.

**Impacto:** cero riesgo de gasto inesperado; código más simple; un fallback honesto (proxy) en vez
de uno que aparentaba funcionar pero no servía para JS.

### 2. `scrape_batch` no es concurrente para los caminos caros (Reddit + fallback CF)
**Líneas 614-633.** `_BATCH_CONCURRENCY=5` solo cubre el primer fetch barato. Detalle:
- **Reddit se fetchea dos veces.** `_fetch_one`→`_fetch` baja el HTML de la página (línea 620,
  que para Reddit suele dar 403 desde IP de datacenter → dispara un retry de proxy desperdiciado),
  ese `html` se **descarta**, y luego `_fetch_reddit(url)` corre **síncrono en el loop post-gather**
  (línea 626), de a uno.
- **El fallback de CF también serializa** (línea 631). Un batch con varias URLs JS-heavy dispara
  crawls de CF uno tras otro, cada uno un poll bloqueante de hasta 120s.

**Impacto:** un batch de 5 URLs que requieren fallback puede tardar ~600s en vez de ~120s.

### 3. Tipo inconsistente de `content` en `scrape_full`
**Líneas 584 vs 599.** En el camino normal `content` es una **lista** de strings (línea 584).
En el fallback de CF se reasigna a un **string** (línea 599). El consumidor no puede confiar en la
forma del campo. → Normalizar a un solo tipo (recomendado: siempre lista, o siempre string).

---

## 🟠 Eficiencia / arquitectura

### 4. Todas las tools `async` bloquean el event loop
**Líneas 544-557, 560-566, 569-602.** Verificado contra el SDK de MCP: una función `async def`
se ejecuta con `await fn(...)` **directo en el event loop**; solo las síncronas (`def`) se mandan a
thread pool vía `anyio.to_thread.run_sync`. Acá `scrape_content/full/metadata` son `async def` pero
llaman `_fetch` (síncrono, `requests.get`) y el poll de CF usa `time.sleep` (línea 118) — todo
bloquea el loop. Solo `scrape_batch` usa `run_in_executor` (línea 538), y solo para el primer fetch.

→ Dos caminos: (a) declarar las tools de un solo fetch como `def` síncronas (el SDK las thread-poolea
solo), o (b) envolver el I/O bloqueante en `run_in_executor`/`anyio.to_thread`. Opción (a) es la más
simple y suficiente para stdio.

### 5. Cache sin límite ni evicción
**Líneas 153-164.** `_cache` nunca expira entradas; el TTL solo se chequea en lectura. La memoria
crece durante toda la vida del proceso. → `OrderedDict` con tope (LRU) o purga periódica de expirados.

### 6. `_fetch` no respeta `robots.txt` ni aplica rate-limiting por dominio
**Líneas 169-202.** Sin throttle entre requests al mismo host. En `scrape_batch` con muchas URLs del
mismo dominio puede gatillar bloqueos. → rate-limit por dominio (la propia doc de CF usa 0.5s default).

---

## 🟡 Robustez / consistencia

### 7. `scrape_metadata` no tiene fallback de proxy ni CF
**Líneas 560-566.** A diferencia de las otras tools, si el sitio bloquea (403/429) devuelve
`"Error: could not fetch"` sin reintentar por proxy. Inconsistente. → Reusar la ruta de `_fetch`
con retry de proxy ya existente.

### 8. Bug de public-suffix en `_to_domain_level`
**`url_ops.py` líneas 156-163.** Toma los últimos 2 labels → `site.co.uk` colapsa a `co.uk`,
`shop.site.com.ar` → `com.ar`. El comentario dice "registrable domain" pero el resultado es incorrecto
para TLDs multi-parte. → usar lista de public suffixes (p. ej. `tldextract`) o documentar la limitación.

### 9. Errores silenciados en masa
**Líneas 55-56, 68-69, 112-113, 131-132, 201-202.** Muchos `except Exception: pass/return None`.
Para un MCP que el agente consume, esto hace que un sitio caído sea indistinguible de uno bloqueado o
de un bug. → loguear el motivo (al menos a stderr) y/o devolver un campo `error` estructurado.

### 10. No hay tests
No existe `tests/` ni dependencias de test en `pyproject.toml`. Las funciones puras de `url_ops.py`
(dedupe, trim, filtros) y los parsers (`_reddit_json_url`, `_to_domain_level`, `_parse_comment_tree`)
son fáciles de testear y ya tienen bugs (#8). → suite mínima de pytest sobre `url_ops` + parsers.

---

## 🟢 Pulido / oportunidades de capacidad

11. **Timeouts hardcodeados** (30s/45s/60s/120s dispersos) → constantes con nombre o params.
12. **`scrape_full` no expone metadata en el fallback CF** — pisa `content` y pierde título/og tags.
13. **Sin paginación de Wayback** (líneas 471-529) — corta en `_WAYBACK_MAX_LIMIT=2000` sin cursor.
14. **Oportunidad: cache persistente opcional** (sqlite) para sobrevivir reinicios del proceso.
15. **Oportunidad: `scrape_content` podría aceptar un selector CSS** para extraer solo una región.

---

## Recomendación de orden de ataque

1. **#1 (fallback CF)** — la red de seguridad está muerta; es el de mayor impacto y bajo esfuerzo.
2. **#2 (batch concurrencia)** — corrige el doble fetch de Reddit y la serialización del fallback.
3. **#3 + #12 (tipo de `content`)** — wart de API que afecta a todo consumidor.
4. **#10 (tests)** — antes de tocar `url_ops`, para no regresionar #8.
5. El resto según prioridad tuya.
