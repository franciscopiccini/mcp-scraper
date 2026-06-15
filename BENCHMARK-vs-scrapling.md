# Benchmark: mcp-scraper vs Scrapling — mismas 10 URLs

Fecha: 2026-06-15. Ejecutado desde la máquina real (no sandbox), con proxy Oxylabs habilitado.
- **mcp-scraper**: `requests` + BeautifulSoup (modo estático), `~/Desktop/Tooling/mcp-scraper`.
- **Scrapling 0.4.9**: `Fetcher` estático (curl_cffi con impersonate de Chrome). NO se probó su modo
  headless (Playwright `StealthyFetcher`/`DynamicFetcher`), que es otra liga (CPU local pesada).
- Criterio de PASS idéntico: texto extraído ≥ 200 chars y sin error/bloqueo.

## Resultado

| Caso | mcp-scraper | Scrapling (estático) |
|------|-------------|----------------------|
| 1. example.com | FAIL 127c | FAIL 142c |
| 2. Wikipedia | **PASS 27.541c** | PASS 30.054c |
| 3. Reddit (thread real) | **PASS 17.567c** | FAIL 143c |
| 4. Hacker News | PASS 2.942c | PASS 3.733c |
| 5. Next.js | PASS 4.214c | PASS 7.180c |
| 6. NYT | PASS 7.113c | PASS 8.305c |
| 7. HTTP 404 | FAIL (correcto) | FAIL (correcto) |
| 8. web.dev | PASS 8.845c | PASS 8.600c |
| 9. sitemap XML | **PASS 556 URLs** | "PASS" 219k chars XML crudo* |
| 10. X/Twitter | PASS 652c | PASS 621c |
| **PASS RATIO** | **8/10** | **7/10** |

\* Scrapling no parsea el sitemap: volcó el XML crudo como texto (219k chars). El MCP hizo el
trabajo real: extrajo 556 URLs estructuradas. No es un empate — es una capacidad del MCP.

## Lecturas honestas (verificadas, no asumidas)

1. **El pass-ratio NO mejora con Scrapling (7/10 vs 8/10).** En este set de URLs, migrar no sube
   la tasa de éxito.

2. **example.com hunde a ambos** por el umbral de 200 chars (es una página legítimamente corta).
   Artefacto del criterio, no fallo real de ninguno.

3. **Reddit: el MCP gana claramente** (17.567c vs 143c). El `Fetcher` estático de Scrapling recibe
   la página de bloqueo de Reddit; el MCP la rescata vía fallback `old.reddit.com`.
   **PERO esto cuesta proxy**: medición real = `direct=1, proxy=2` en ese caso. (El contador del
   primer benchmark decía 0 porque `_fetch_reddit` bypassa `_fetch` — corregido al instrumentar
   `requests.get` directamente.)

4. **"Más chars" de Scrapling = mayormente ruido.** En next.js, Scrapling devuelve +2.966 chars,
   pero el 36% de los fragmentos son duplicados (nav/boilerplate). El MCP dedupea
   (135 frags limpios vs 211 con repeticiones). Para alimentar un LLM, la salida del MCP es más limpia.

5. **El set NO ejercitó la fortaleza real de Scrapling.** curl_cffi+impersonate sirve para *derrotar
   bloqueos* — pero las 10 URLs respondieron 200 a `requests` plano (salvo Reddit, que el MCP
   resuelve por proxy). Para saber si Scrapling gana en sitios que bloquean de verdad
   (Cloudflare challenge, Akamai, DataDome), haría falta una URL que bloquee `requests` y ceda a
   impersonate. **Este set no la tiene.** Conclusión pendiente para ese escenario.

## Veredicto

**No migrar por ahora.** Tu MCP empata o gana en este set, y tiene ventajas que Scrapling estático
no da: routing por plataforma (Reddit, sitemap parseado), salida deduplicada lista para LLM, huella
de instalación liviana (4 deps vs ~20 incl. Playwright), e interfaz MCP nativa.

## Anexo: test contra naranjax.com (Cloudflare) — 2026-06-15

El set de 10 URLs no incluía un sitio con anti-bot real. naranjax.com (que suele bloquear por
Cloudflare) se probó aparte para cerrar ese gap.

| Ruta | naranjax.com/ |
|------|---------------|
| `requests` directo (MCP) | 200, 5.619c de texto real |
| `requests` + proxy Oxylabs | 200, 5.560c (idéntico, el proxy no cambia nada) |
| MCP `scrape_content` | 200, 5.619c — **OK**, contenido real |
| Scrapling curl_cffi | 200, 6.941c — **OK**, contenido real |

**Verificado (no asumido):** los 144 fragmentos extraídos son contenido real de la home —
23 fragmentos largos (>80c) de marketing y descripción de productos
(*"Con Naranja X accedés a una cuenta gratis…"*, Plan Z, cuotitas, etc.), no un nav-shell vacío
ni una página de challenge. Hay 1 script `challenge-platform` de Cloudflare (Turnstile en
background), pero el body llega por SSR a cualquier fetcher estático.

**Lecturas honestas:**
1. **En este test, naranjax NO hizo bloqueo duro a ninguno de los dos.** Sirvió contenido SSR
   real tanto a `requests` como a curl_cffi. El MCP funciona bien acá.
2. **El usuario reporta que *suele* bloquear** (experiencia de primera mano). Un fetch exitoso
   no lo refuta: los challenges de Cloudflare son intermitentes / por reputación de IP. Puede
   bloquear en otro momento o desde otra IP.
3. **La pregunta clave sigue SIN respuesta:** ¿curl_cffi vence donde `requests` falla en un
   bloqueo DURO (challenge 403 / Turnstile forzado)? naranjax no hard-blockeó a ninguno en este
   test, así que no discrimina. Para responderlo haría falta capturar el sitio en estado de
   bloqueo activo (403 + challenge sin SSR).
4. Si naranjax algún día sirve el body solo por JS client-side (no fue el caso hoy), **ningún**
   fetcher estático —ni el MCP ni Scrapling curl_cffi— lo resolvería; requeriría el modo
   Playwright de Scrapling (CPU local pesada, choca con "gratis salvo proxy").

## Mejoras concretas que el benchmark sugiere para el MCP

- **[COSTO] Reddit fuerza proxy aunque `old.reddit.com` responde 200 directo** (`_fetch_reddit_html`).
  Probar directo primero y usar proxy solo si bloquea → ahorra cuota. (Verificado: old.reddit 200 directo.)
- **[CAPACIDAD] Considerar curl_cffi como motor de `_fetch`** en vez de `requests`: el impersonate de
  Scrapling pasó todos los sitios sin proxy. Adoptar `curl_cffi` (dep liviana, sin Playwright) podría
  reducir dependencia del proxy en sitios con anti-bot por TLS fingerprint. Es la mejora de mayor
  palanca que surge de comparar los dos.
- **[OPCIONAL] SPAs JS-heavy**: si alguna vez se necesita, el modo Playwright de Scrapling las
  resolvería — pero choca con "gratis salvo proxy" en CPU. No es prioridad.
