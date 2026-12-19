# Carlo MCP Code Mode (Host Linux, opt-in)

Servidor MCP stdio em biblioteca padrão Python (`tools/mcp_carlo.py`) para
automação Android no padrão **Code Mode**, independente do cliente Geppetto
(referência issue #10).

Referências oficiais:
- Cloudflare Code Mode MCP: https://developers.cloudflare.com/agents/model-context-protocol/guides/build-codemode-mcp-server/
- MCP Transports (2025-11-25): https://modelcontextprotocol.io/specification/2025-11-25/basic/transports

## Requisitos e instalação

- **Host Linux** com `bubblewrap` (`bwrap`) e `adb` no `PATH`.
- **Python do sistema** (3.11+):
  - **Fedora**: `/usr/bin/python3` com `/usr/lib`, `/usr/lib64` e symlinks `/lib`, `/lib64`.
  - **Debian/Ubuntu**: `/usr/bin/python3` com `/usr/lib` (multiarch) e `/lib64`.
- **Ambiente virtual (venv)** criado com o Python do sistema e dependência fixada:

```sh
/usr/bin/python3 -m venv .venv-mcp
.venv-mcp/bin/pip install -r tools/requirements-mcp.txt
```

`tools/requirements-mcp.txt` fixa `quickjs-ng==0.18.0.2`. O servidor falha de
forma fechada (*fail closed*) se `bwrap` ou `quickjs-ng` estiverem ausentes.

## Execução e configuração MCP

```sh
.venv-mcp/bin/python3 tools/mcp_carlo.py \
  --serial emulator-5554 \
  --manifest dist/manifest.json
```

- `--serial SERIAL` (obrigatório, repetível): lista explícita de dispositivos
  autorizados. O servidor nunca enumera dispositivos não configurados nem
  escolhe um alvo padrão.
- `--allow-physical SERIAL` (opcional, repetível): autoriza um dispositivo
  físico específico; exige que o mesmo serial esteja em `--serial` (não existe
  permissão global).
- `--manifest dist/manifest.json` (opcional): necessário apenas para
  `android.hierarchy(serial)`; toque, arraste, teclas, texto e `info` funcionam
  mesmo sem manifesto.
- `--timeout SEGUNDOS` (opcional, padrão `45`): prazo monotônico por chamada
  `code` (reserva 5 s para teardown).

Trecho de configuração em um cliente MCP stdio:

```json
{
  "mcpServers": {
    "carlo": {
      "command": "/caminho/para/.venv-mcp/bin/python3",
      "args": [
        "/caminho/para/tools/mcp_carlo.py",
        "--serial",
        "emulator-5554",
        "--manifest",
        "/caminho/para/dist/manifest.json"
      ]
    }
  }
}
```

## Protocolo MCP stdio

- Transporte JSON-RPC 2.0 por linha em `stdin`/`stdout` (`stdout` carrega
  exclusivamente mensagens do protocolo).
- Negocia `2025-11-25`, `2025-06-18`, `2025-03-26` e `2024-11-05`; para versões
  desconhecidas anuncia `2025-11-25`.
- Suporta `initialize`, `notifications/initialized` (sem resposta), `ping`,
  `tools/list` e `tools/call`.
- Expõe uma única ferramenta: `code`, com argumento `{ "code": "<js>" }`.
- Recupera após linha JSON inválida (`-32700`) e encerra de forma limpa em EOF,
  `SIGTERM` ou `SIGINT`.

## API `android` e exemplo JS

O código JS deve avaliar para uma função (ex.: `async () => { ... }`) e recebe
apenas o objeto global congelado `android`:

| Função | Comportamento |
|---|---|
| `android.devices()` | Lista `{ serial, allowPhysical }` configurados |
| `android.info(serial)` | Perfil/estado do alvo (`emulator`, `androidApi`, `abi`, `hierarchyAvailable`, `hierarchyReason`) |
| `android.tap(serial, x, y)` | Toque em coordenadas inteiras (`0..100000`) |
| `android.swipe(serial, x1, y1, x2, y2, durationMs)` | Arraste (`durationMs` em `1..10000`) |
| `android.press(serial, key)` | Tecla da allowlist (`HOME`, `BACK`, `ENTER`, `TAB`, `DEL`, `ESCAPE`, `SPACE`, `DPAD_*`, `APP_SWITCH`, `MENU`, `VOLUME_UP`, `VOLUME_DOWN`); sem desbloquear ou desligar |
| `android.typeText(serial, text)` | Texto ASCII imprimível (`0x20..0x7E`, 1..256 chars, sem `%`; espaços codificados como `%s` via `shlex.join`) |
| `android.hierarchy(serial)` | Snapshot XML completo via `carlo serve` (`hierarchy.dump`) |

Exemplo:

```js
async () => {
  const devs = await android.devices();
  const serial = devs[0].serial;
  const info = await android.info(serial);
  if (info.emulator) {
    await android.press(serial, "HOME");
  }
  return { serial, api: info.androidApi, hierarchy: info.hierarchyAvailable };
}
```

## Isolamento, limites e limpeza

- **Sandbox fail-closed**: cada chamada `code` inicia um novo processo
  QuickJS-NG sob `bwrap --unshare-all --die-with-parent --cap-drop ALL
  --clearenv --new-session`, sem rede, sem `/usr/bin`, `/bin`, `/usr/lib`,
  `/usr/lib64` inteiros, sem `/home`, sem `/tmp` do host, sem repositório e sem
  `adb`. Apenas o binário Python canônico, a biblioteca padrão do Python (sem
  `site-packages` de terceiros), as bibliotecas dinâmicas (`.so`) realmente
  utilizadas (resolvidas via `ldd` com cache por processo), `tools/mcp_guest.py`
  e o pacote `quickjs` (`quickjs/` + `_quickjs*.so`) são montados em
  somente-leitura.
- **Execução serial, cancelamento e escrita stdio**: o servidor processa uma
  requisição por vez. Notificações de cancelamento (`notifications/cancelled`)
  ou EOF em `stdin` durante uma chamada `code` em andamento não interrompem a
  execução de forma assíncrona (cancelamento MCP é opcional/`MAY`); `SIGINT` e
  `SIGTERM` interrompem prontamente tanto em espera ociosa quanto durante a
  execução no guest, garantindo teardown. A escrita em `stdout` é não
  bloqueante com deadline (5 s) e encerra limpamente em `BrokenPipe`/EOF se o
  cliente deixar de ler.
- **Limites**: código até 16 KiB, saída JSON até 64 KiB, até 16 operações por
  chamada, pilha 512 KiB, memória 64 MiB, `RLIMIT_CPU` hard no worker +
  deadline monotônico de parede no pai (padrão 45 s com reserva de limpeza de
  `min(5 s, 25% do timeout)` e margem emergencial fixa de 0,5 s para reap após
  `kill()`; `set_time_limit` do QuickJS não é usado por incompatibilidade com
  callbacks Python). Promises não resolvidas falham com `unsettled_promise`.
  `tools/call` exige `initialize` prévio e `id` JSON-RPC inteiro ou string.
- **Privacidade**: código JS, conteúdo de UI, XML, `stderr` do guest e
  identificadores de sessão nunca são registrados nem ecoados em erros.
- **Hierarquia e dispositivos físicos**: usa `resolve_artifact` e
  `ServeSession` + `ControlClient` de forma *lazy* (no máximo uma sessão por
  dispositivo dentro da chamada `code`), respeita o timeout de 30 s do agente e
  encerra sempre em *best-effort* com prazo próprio de limpeza (incluindo erro,
  timeout, EOF, `SIGTERM`/`SIGINT`). Em dispositivo físico, recusa se houver
  serviço de acessibilidade ativo e verifica a restauração de
  `accessibility_enabled` ao encerrar (reportando `accessibility_not_verified`
  se o prazo de limpeza expirar antes da checagem). Vídeo MCP não faz parte
  deste escopo inicial.

## Validação

- Testes unitários de controlador Android, `android_session`, `serve_session` e
  protocolo MCP no host (`python3 -m unittest discover -s tools -p 'test_*.py' -v`),
  incluindo testes reais do sandbox `bwrap` + `quickjs-ng` no venv.
- **Evidência observada em dispositivo pelo orquestrador**:
  - **Emulador Android 14 / API 34 (`x86_64`, fingerprint de referência)**:
    cliente SDK MCP `2025-11-25` executou programa composto (`info`, `tap`,
    `hierarchy`) com mudança de estado da fixture observada na mesma chamada
    `code`; sessão, `adb forward`, acessibilidade e fixture encerraram limpos.
    A correção da corrida de limpeza passou 3 timeouts seguidos com recuperação.
    Build nativo `x86_64`/`arm64` e lookup/inventário Binder passaram; no smoke
    agregado de acessibilidade há oito falhas preexistentes no baseline, com 20
    ciclos e recuperação `TERM`/`INT`/`KILL` (conflito e limpeza) observados
    separadamente.
  - **Dispositivo físico Samsung Android 16 / API 36 (`arm64-v8a`, build fora
    da matriz fixada)**: via SDK MCP, `info`, `swipe` e `BACK` validados
    (Settings saiu do foreground) e `hierarchy_unavailable` retornado conforme
    esperado; verificações de `adb forward` e estado de acessibilidade passaram
    na repetição. Um diretório residual de tentativa anterior foi limpo pelo
    orquestrador (sem declaração de suporte amplo a dispositivos físicos).
