# Carlo

*Puppet of Geppetto.*

Agente Android nativo em Rust para fornecer **hierarquia de interface** e
**streaming de vídeo** ao [Geppetto](https://github.com/desodre/Geppetto).
Arquitetura escolhida: Binder + NDK, executando como usuário `shell` por meio do ADB.

**Estado atual:** fundação nativa, lookup Binder e bootstrap de sessão de
acessibilidade validados no emulador de referência API 34 x86_64. Registro, callback
`init` e unregister funcionam sem Java. Existe um snapshot completo da hierarquia
(`hierarchy-probe`, `hierarchy-dump`) para um único build fixado, executado nesse build
(evidência em [docs/validation/p4-hierarchy-core.md](docs/validation/p4-hierarchy-core.md)); `serve` ainda não o
oferece. Do protocolo existem o framing, um canal de controle com
handshake e um canal de vídeo vinculado à mesma sessão (`serve`). O stream de
vídeo só existe no único build fixado do espelhamento de display, onde foi
executado por este caminho. Versão de desenvolvimento:
`0.1.0`, sem release publicada do agente completo.

## Propósito

Carlo concentra a aquisição de dados do dispositivo: árvores de acessibilidade,
informações de display e vídeo H.264. O host recebe esses dados para inspeção,
automação e coleta de evidências.

| Carlo | ADB e Geppetto |
|---|---|
| Hierarquia XML e metadados do snapshot | Toque, entrada de texto e comandos de sistema |
| Captura de display e encoder H.264 | Implantação e início do agente |
| Canais de controle e vídeo | Gerenciamento da conexão com o dispositivo |
| Capacidades, diagnóstico e encerramento da sessão | Seletores, esperas, asserts e execução de testes |
| Limites de buffers e recursos do agente | Decodificação, visualização e gravação no host |

A meta é um processo nativo próprio, sem APK, DEX ou ponte Java. ADB permanece no
transporte. O acesso aos serviços privados do Android precisa ser provado por versão;
a escolha de Rust não garante, por si, menor memória ou maior desempenho.

## Roadmap

Os estados, checklists e evidências ficam no [board do GitHub](https://github.com/users/desodre/projects/11/views/1).
As 11 etapas são issues pai, com [71 subissues nativas](docs/ISSUES.md).
O [kanban local](KANBAN.md) preserva a referência inicial das tarefas; o
[plano técnico](PLANO.md) registra escopo, decisões, limites e critérios de conclusão.

| Etapa | Entrega | Dependências principais |
|---|---|---|
| [P0](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/1) | Build Android, CLI inicial, diagnóstico e execução nativa | Nenhuma |
| [P1](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/2) | Binder, callbacks e leitura de nó real | P0 |
| [P2](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/3) | Encoder NDK e prova de captura real | P0 |
| [P3](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/4) | Protocolo v1 e canais independentes | P0; consolidar após provas P1/P2 |
| [P4](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/5) | Hierarquia completa, XML e atualização consistente | P1 e P3 |
| [P5](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/6) | Streaming H.264 configurável | P2 e P3 |
| [P6](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/7) | Rotação, geometria e mudanças de display | P4 e P5 |
| [P7](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/8) | Recuperação e limites de recursos | Acompanha implementação desde P0 |
| [P8](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/9) | Compatibilidade Android/ABI e distribuição | Recursos nativos comprovados e recuperação |
| [P9](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/10) | Cliente host e integração opcional com Geppetto | P3, P4, P5 e encerramento confiável |
| [P10](https://github.com/desodre/Carlo-puppet-of-geppetto/issues/11) | Testes, benchmarks e otimização gradual | Acompanha cada etapa desde P0 |

P1 e P2 têm dependências independentes; falha de uma prova não torna a outra
concluída nem exige mudança silenciosa de arquitetura. P7 e P10 são trabalho
contínuo, mesmo aparecendo como cartões próprios no quadro.

## Primeiro marco

Executar um binário nativo no Android 14/API 34 que:

- Inicie como `shell` e informe capacidades do ambiente.
- Leia um nó real e observe atualização após mudança na tela.
- Gere H.264 sintético e comprove captura de imagem real.
- Libere referências Binder, sockets, Surface e codec ao encerrar.

Esse marco valida a rota nativa antes da consolidação do protocolo e da integração
com Geppetto. Vídeo sintético isolado não comprova captura da tela.

## Plataformas planejadas

| Alvo | Papel no desenvolvimento | Estado |
|---|---|---|
| Android 14/API 34, x86_64 | Primeira referência em emulador | Registro/init/unregister validados; hierarquia pendente |
| arm64 em dispositivo físico | Validação em dispositivo físico | A validar após primeira referência |
| APIs 35 e 36 | Próximos perfis de compatibilidade | Planejado |
| APIs 29–33 | Avaliação posterior de viabilidade | Sem suporte anunciado |

Cada perfil deverá registrar revisão AOSP, contratos Binder, dependências e testes
executados. Não há matriz de dispositivos suportados nesta fase.

## Desenvolvimento

Rust **1.96.0** é fixado em `rust-toolchain.toml`; NDK **28.2.13676358 (r28c)**
em `android-build.json`. Ferramentas host requerem Python 3.11+ e ADB.

```sh
cargo run -- --help
cargo run -- --version
cargo run -- doctor --json
```

Doctor no host produz JSON e retorna **69** porque não é um runtime Android.
No emulador, verifica a fundação e informa explicitamente capacidades ainda
indisponíveis.

`serve --session-dir <dir>` abre o canal de controle (#31, #32): valida o
diretório (absoluto, real, do próprio usuário, modo 0700), cria `control.sock`
(0600), imprime uma linha JSON de prontidão com o identificador de sessão, aceita
exatamente um cliente do mesmo UID e responde `hello`, `ping`, `capabilities` e
`shutdown`. Hierarquia e `stats` ainda não existem e respondem `unavailable`.

Depois do `hello`, o mesmo socket admite mais uma única conexão, o canal de
vídeo (#30, #35): credenciais do par antes de qualquer leitura e um quadro
`{"command":"attach","channel":"video","session":"<hex>"}` em até 5 s, dentro
de uma janela de 10 s; depois disso o listener é fechado. Sem canal de vídeo a
sessão segue só com controle. `channels` informa o estado; `video.start`
(#44, #51: display 0, tamanho máximo, fps, bitrate, encoder `default`) responde
a configuração aceita, a geração e o codec; `video.stop` responde o motivo e
contadores. Os pacotes de vídeo (#46) têm cabeçalho de 24 bytes com tipo, flag
de keyframe, geração, PTS e dimensões: `config` (SPS/PPS) antes do primeiro
`media`, que é um keyframe, e `end` fechando cada geração. O controle nunca
espera pelo par de vídeo: um consumidor parado encerra apenas o stream e o canal
de vídeo. O stream só funciona no build fixado do espelhamento
(Samsung a16x API 36 arm64, shell); em qualquer outro alvo, inclusive o host e a
referência API 34, `video.start` responde `unavailable` e as capacidades
`display_capture` e `h264_stream` do doctor ficam `false`; `serve_protocol`
passa a `true`. Se a plataforma negar a criação do arquivo de socket (visto em
Samsung API 36: `EACCES` em diretório 0700 do shell), o agente usa um socket
abstrato `carlo-<32 hex>` aleatório e informa `"transport":"abstract"` na linha
de prontidão; a checagem de credenciais do par, o cliente único e o identificador
de sessão passam a ser todo o controle de acesso. Contrato em
[docs/protocol.md](docs/protocol.md). `tools/smoke_serve.py` expõe com
`adb forward` `localfilesystem:` ou `localabstract:` conforme o transporte.
`tools/smoke_video_stream.py` prova os dois canais, duas gerações de stream,
`ping` respondido em até 1 s durante o stream e a decodificação no host com
ffprobe; o stream é conteúdo real da tela, fica só em memória/diretório
temporário privado e é sempre apagado. O canal de vídeo e o stream foram
executados no build fixado; evidência em
[docs/validation/p3-video-channel.md](docs/validation/p3-video-channel.md).

```sh
python3 tools/smoke_serve.py --serial emulator-5554 --manifest dist/manifest.json
python3 tools/smoke_video_stream.py --serial <serial> --allow-physical
```

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
python3 -m unittest discover -s tools -p 'test_*.py' -v
export ANDROID_NDK_HOME=/path/to/android-sdk/ndk/28.2.13676358
python3 tools/build_android.py
python3 tools/android_session.py --serial emulator-5554 --manifest dist/manifest.json
```

O build gera dois binários e `dist/manifest.json`, verificando ELF/ABI, alinhamento
16 KiB e hashes. API 29 é piso de compilação candidato; API 34 é alvo inicial de
execução. Alinhamento ELF não equivale a teste em kernel com páginas de 16 KiB.

A sessão recusa aparelho físico por padrão, valida API/ABI/hash e executa em
diretório exclusivo, removido ao terminar. `--allow-physical` exige autorização
prévia para esse aparelho. Os comandos disponíveis são `doctor`, `version`,
`binder-probe`, `accessibility-probe`, `accessibility-hold`, `node-query-probe`, `node-read-probe`,
`hierarchy-probe`, `hierarchy-dump`, `hierarchy-tests`,
`video-encode-probe`, `video-encode-dump`, `surface-parcel-probe`, `display-mirror-probe`,
`display-mirror-dump`, `display-fault-probe` e `video-tests`; use
`--report` para salvar evidência JSON e `--timeout` para prazo limitado.
Comandos de saída binária (`video-encode-dump`, `display-mirror-dump`) e o XML de
`hierarchy-dump`, que contém conteúdo da tela, exigem `--binary-output <arquivo>`. `serve` bloqueia à espera de cliente e por isso é
exercitado por `tools/smoke_serve.py`, não por esta sessão.
Smoke test em emulador já iniciado:

```sh
python3 tools/smoke_android.py --serial emulator-5554 \
  --manifest dist/manifest.json --output results/p0-smoke
```

[Evidência de P0](docs/validation/p0-2026-10-31.md) distingue execução x86_64 de
cross-build arm64.

A prova Binder resolve quatro funções C de `libbinder_ndk.so`, consulta
`accessibility`, faz ping e verifica um nome de controle ausente. Executa somente
em Android API 34 sob UID 2000. Usa FFI mínima, sem dependências novas; a API de
ServiceManager é de plataforma e não faz parte do stub público do NDK.

```sh
python3 tools/android_session.py --serial emulator-5554 --command binder-probe \
  --timeout 15 --report results/binder-probe.json
python3 tools/binder_inventory.py --serial emulator-5554 \
  --output results/binder-symbols.json
```

`binder-probe` emite resultado em JSON: retorna 0 para a prova completa de lookup/ping,
69 para alvo, biblioteca, símbolos ou serviços indisponíveis. `hierarchy_available`
continua `false`. Chamadas Binder síncronas dependem do timeout do helper para
encerramento forçado; o comando direto não oferece cancelamento interno.
[Decisão, fontes e evidência P1.1](docs/validation/p1-1-binder.md).

`accessibility-probe` registra uma sessão exclusiva, espera o callback `init` por
até 5 segundos e faz unregister. Opcionalmente mantém a conexão por até 10 segundos:

```sh
cargo run -- accessibility-probe --hold-ms 1000
python3 tools/android_session.py --serial emulator-5554 --command accessibility-probe
```

No host, `cargo run` valida a CLI e retorna indisponível. Para executar a prova,
use o helper ADB no emulador. A chamada privada requer o fingerprint exato da imagem de referência; outro
runtime recebe JSON indisponível/exit 69. Sessão concorrente é recusada. SIGINT e
SIGTERM solicitam cleanup; o host mantém timeout para chamadas Binder presas.
`hierarchy_available` continua `false`: conexão inicializada não significa leitura
de nós. [Plano aplicado](docs/plans/p1-accessibility-session.md),
[contratos e prova da sessão](docs/validation/p1-session.md).

`node-query-probe` consulta e decodifica a raiz da janela ativa; emite apenas
metadados (`fields_decoded=true`). Para receber os campos como dados em stdout:

```sh
python3 tools/android_session.py --serial emulator-5554 --command node-read-probe
```

`node-read-probe` inclui texto, pacote/classe, descrição, IDs, filhos, bounds e
booleanos. Não salva ou registra conteúdo em logs do agente. O helper, quando
invocado diretamente, imprime o JSON como dados do comando; `--report` persiste
esse resultado se solicitado. O smoke da fixture compara dados em memória e salva
apenas verificações sem texto.

Decoder inicial API 34: strings UTF-8/UTF-16, texto simples, limites de parcel e
coleções. Spans não vazios, TouchDelegate, ExtraRendering e referências Binder/FD
retornam `unsupported_node_layout`. Bundles extras têm limites validados, mas seu
conteúdo é omitido (`extras_omitted=true`). Não há promessa de suporte a qualquer UI.

`video-encode-probe` codifica 30 quadros gerados por EGL/GLES (360×640, 15 fps,
1,5 Mbit/s) com AMediaCodec e emite apenas metadados do stream; `video-encode-dump`
emite o H.264 Annex B em stdout. Os quadros são sintéticos: nenhum display é lido,
`screen_capture` e `video_available` permanecem `false`. Disponível só no perfil
executado (API 36 arm64, `shell`); os demais retornam `unsupported_profile`.

`surface-parcel-probe` serializa a surface de entrada de um encoder iniciado e
sem quadros com `ANativeWindow_writeToParcel` (NDK público, API 34+) em um parcel
local e informa magic `bque` e presença do Binder produtor. Nada é transacionado,
nenhum display é tocado e o nome da surface vira apenas seu comprimento. Contrato em
[docs/compat/surface-parcel.json](docs/compat/surface-parcel.json); evidência em
[docs/validation/p2-3-surface-parcel.md](docs/validation/p2-3-surface-parcel.md).

`display-mirror-probe` espelha o display padrão no encoder H.264: envia uma única
transação privada `IDisplayManager.createVirtualDisplay` (apenas a flag
`AUTO_MIRROR`) com a surface de entrada do encoder, drena a saída com prazos
limitados e libera o display, inclusive em erro. `display-mirror-dump` emite o
H.264 Annex B em stdout — esse stream contém o conteúdo da tela. O contrato vale
só para um build exato (Samsung a16x, API 36 arm64, `shell`, fingerprint em
[docs/compat/samsung-a16x-api36-display.json](docs/compat/samsung-a16x-api36-display.json));
qualquer outro perfil retorna `unsupported_profile` sem nenhuma chamada Binder.
`screen_capture` só é `true` quando ao menos um quadro decodificável chegou e o
display foi criado e liberado; `video_available` permanece `false`. Janelas
seguras saem em branco e tela desligada não produz quadros. Executado nesse build; evidência em
[docs/validation/p2-2-display-mirror.md](docs/validation/p2-2-display-mirror.md).

Antes de pedir o espelho, a sessão lista os displays (`IDisplayManager.getDisplayIds`)
e exige o display alvo na lista. Três falhas têm classe própria em
`outcome.failure_class`, nunca fundidas num erro genérico: `permission_denied`
(`SecurityException` do serviço), `display_absent` (alvo fora da lista; nenhum
display é pedido) e `unsupported_format` (o encoder recusa a configuração antes de
qualquer chamada ao serviço de display). `display-fault-probe` provoca as três em
sessões isoladas, no mesmo build exato, e só passa se cada uma devolver exatamente
a sua classe e nenhum display for criado; `screen_capture` e `video_available`
ficam `false`. A listagem e o `display-fault-probe` foram executados nesse build;
`tools/smoke_display_mirror.py` reconhece o marcador da fixture no vídeo
decodificado. Evidência em
[docs/validation/p2-4-capture-faults-fixture.md](docs/validation/p2-4-capture-faults-fixture.md). O emulador de referência
API 34 x86_64 não foi executado e permanece não suportado; dependências de runtime
e perfis em [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md).

```sh
python3 tools/build_accessibility_tests.py --target aarch64-linux-android
python3 tools/smoke_video_encoder.py --serial <serial> --allow-physical \
  --tests-manifest dist/native-tests/manifest.json --output results/video-encoder
```

O smoke exige `ffmpeg`/`ffprobe` no host e confere contagem de quadros, dimensões e
o padrão desenhado. [Prova do encoder sintético](docs/validation/p2-1-synthetic-encoder.md).

Resultado nulo difere de `query_rejected` (janela/permissão/estado remoto não
distinguíveis). A janela pode ficar disponível após init; a prova informa rejeição
sem retry automático. Callback tem deadline de 5 s; host cobre Binder preso.
[Plano #23/#78](docs/plans/p1-node-decoder.md)
e [validação](docs/validation/p1-node-decoder.md).

`hierarchy-probe` e `hierarchy-dump` fazem um snapshot completo da hierarquia:
registram uma sessão (flags exatamente 1, sem suprimir os serviços de
acessibilidade do usuário), enumeram as janelas de todos os displays, percorrem
cada árvore com prefetch de descendentes e fazem unregister. O probe emite só
JSON com contadores, limites e o erro tipado, sem texto, IDs, pacotes, classes,
títulos ou bounds; o dump emite o XML compatível com uiautomator, que **é**
conteúdo da tela, ou nada (exit 69) se o snapshot não for completo. Não há
cache nem atomicidade: árvore que muda durante a leitura gera até duas novas
tentativas e depois `inconsistent_snapshot`; limites (10 s, 10.000 nós,
profundidade 128, XML de 4 MiB) geram `truncated`; nós com spans ou campos sem
layout fixado geram `unsupported_node`. Rotação é informada como `unknown`.

```sh
python3 tools/android_session.py --serial <serial> --allow-physical \
  --command hierarchy-probe --timeout 30 --report results/hierarchy-probe.json
python3 tools/android_session.py --serial <serial> --allow-physical \
  --command hierarchy-dump --timeout 30 --binary-output results/hierarchy.xml
```

Só o perfil `samsung_a16x_api36` (fingerprint, API 36, arm64 e UID 2000 exatos)
executa; o emulador de referência API 34 e qualquer outro aparelho recebem
`unsupported_profile` sem nenhuma chamada Binder. O contrato foi lido do
`framework.jar`/`services.jar` desse build e **nada disto foi executado em
dispositivo até agora**: a primeira execução pode refutar partes do contrato, e
o probe nomeia o campo que falhar. [Contrato XML, limites e erros](docs/hierarchy.md),
[contrato do perfil](docs/compat/samsung-a16x-api36-accessibility.json).

Códigos do agente: 0 sucesso, 64 argumentos inválidos, 69 indisponível (inclui
diretório de sessão ou socket recusado), 74 I/O/JSON ou sessão `serve` encerrada
com falha (handshake, framing, prazo, par recusado ou sinal).
Timeout do helper retorna 124. Detalhes em [CONTRIBUTING.md](CONTRIBUTING.md).

### MCP Code Mode (host Linux, opt-in)

`tools/mcp_carlo.py` oferece um servidor MCP stdio (JSON-RPC 2.0, ferramenta
única `code`) independente do Geppetto, executando JavaScript em QuickJS-NG
isolado por `bubblewrap` (`tools/requirements-mcp.txt`). Requer `--serial`
explícito (`--allow-physical SERIAL` por dispositivo) e `--manifest` opcional
para `android.hierarchy(serial)`. Documentação completa em
[docs/mcp-code-mode.md](docs/mcp-code-mode.md).

## Acompanhamento

- [Board no GitHub](https://github.com/users/desodre/projects/11/views/1): acompanhamento operacional, tarefas e evidências.
- [Issues](docs/ISSUES.md): 11 pais e 71 subissues nativas, com labels e branches planejadas.
- [CONTRIBUTING.md](CONTRIBUTING.md): ciclo issue → branch → PR → aceite.
- [KANBAN.md](KANBAN.md): referência inicial das tarefas.
- [PLANO.md](PLANO.md): arquitetura e detalhamento técnico P0–P10.

Cada avanço deve registrar comportamento entregue, validação e limitações.
Benchmarks do agente Java anterior servem como referência experimental; desempenho
e viabilidade da implementação nativa ainda precisam ser medidos.
