# vsphone-termux

Sistema 100% independente para provisionar e monitorar VMs **VSPhone** (1 conta por VM) pelo **Termux** + **Painel VSPhone** próprio no Mac (porta **`8788`**, convivendo lado a lado com o sistema antigo da CloudBlue na porta `8787` sem conflito).

Sem dependências externas: usa apenas Python 3 padrão no Mac e no Termux.

---

## 1. No Mac: Painel VSPhone + Pasta Automática de Clones (`.txt`)

1. Dê duplo clique em `PAINEL VSPHONE.command` (ou rode `python3 panel/server.py` na raiz do repositório).
2. **(Opcional — sem instalar Tailscale nas VMs):** dê duplo clique em `TUNEL PAINEL VSPHONE.command` para abrir um túnel HTTPS temporário (`https://*.trycloudflare.com`) apontando para a porta `8788`. A UI web e o CRUD de contas continuam bloqueados fora de `127.0.0.1` (rejeitam qualquer requisição com cabeçalho de túnel/proxy ou `Host` externo); apenas as rotas autenticadas por `X-Sync-Token` respondem pelo túnel.
3. O painel abre em `http://127.0.0.1:8788/` (acesso web restrito a `localhost`), gera o token em `panel/data/sync_token.txt` (`chmod 600`) e cria automaticamente a pasta monitorada:
   - **Jogue seus `.txt` aqui:** `panel/importar_clones/`
   - **Movidos após importar:** `panel/importar_clones/importados/`
   - **Relatórios de linhas inválidas (se houver):** `panel/importar_clones/erros/`
3. Formatos aceitos nos arquivos `.txt` (e no botão **Importar Lote** da UI):
   - `user:pass:_|WARNING:-DO-NOT-SHARE-THIS.--...` (clones comprados)
   - `user:pass:email:email_pass:_|WARNING:...`
   - `user:pass` ou JSON
   - Separadores `:`, `|` ou `;` (o cookie `_|WARNING:...` é isolado antes do split e nunca é cortado).
4. Contas novas importadas entram em status **`estoque`** (com `username`, `password` e `cookies` salvos em `panel/data/accounts.sqlite3`).

---

## 2. Em cada VM VSPhone nova (Termux com root)

Se estiver usando o túnel (`TUNEL PAINEL VSPHONE.command`), ele já imprime o comando completo pronto com `--panel-url` e `--token` (nesse caso o setup só pergunta a key do Banana Hub — ou **0 perguntas** se adicionar `--key SUA_KEY`).

Ou rode diretamente no Termux:

```bash
pkg update -y && pkg install -y git python && git clone https://github.com/viniciusdematos/vsphone-termux.git ~/vsphone-termux && cd ~/vsphone-termux && bash bootstrap.sh
```

O `bootstrap.sh` instala os comandos globais `vsphone` e `watchdog-vs`, repassa quaisquer flags (`--panel-url`, `--token`, `--key`, `--no-start`...) e executa o **setup rápido (`vsphone setup`)** quase sem perguntas:
1. **Numeração de VM automática (`VSPHONE_01`, `VSPHONE_02`...):** não pergunta label da VM; o próprio Painel VSPhone atribui o próximo número livre ao puxar a conta (ou gera um ID local único se o painel estiver `off`).
2. **Conexão com o Painel automática:** usa `--panel-url`/`--token` se informados, ou detecta automaticamente se a URL salva (ex.: Tailscale) já responde sem perguntar nada.
3. **Arceus X automático:** se já estiver instalado, mantém; se não estiver e houver `.apk` em `/sdcard/Download/`, instala direto sem menu.
4. **Login automático:** puxa o próximo clone livre do estoque do Painel VSPhone e injeta o cookie (se a VM já tiver conta configurada, mantém; para trocar use `vsphone login --from-panel` ou `--relogin`).
5. **Banana Hub:** pede a key apenas se ainda não houver key instalada nem `--key`.
6. **Otimização de RAM + Watchdog:** aplica o pacote completo de RAM (`ClientAppSettings.json`, `00_lite_optimizer.lua`, `watchdog_telemetry.lua`, isolate e debloat) e inicia o watchdog em background automaticamente (use `--no-optimize`, `--no-start` ou `--advanced` se quiser responder tudo manualmente).

---

## 3. Comandos rápidos no Termux

```bash
vsphone doctor                    # checa root, Arceus X, key, FFlags e ping no Painel VSPhone (:8788)
vsphone start                     # inicia o watchdog em background
vsphone stop                      # para o watchdog
vsphone status                    # PID, conta, key mascarada, RAM cgroup e último status
vsphone logs -f                   # acompanha log ao vivo

vsphone login --from-panel        # puxa próximo clone livre do estoque do painel e injeta cookie
vsphone login --from-panel --username NOME  # puxa uma conta específica do painel
vsphone login                     # cola cookie .ROBLOSECURITY manualmente

vsphone set-key                   # define/troca a key do Banana Hub desta VM
vsphone set-key --show            # mostra a key mascarada
vsphone set-panel-url <URL>       # atualiza a URL do túnel HTTPS do painel (ex: https://xxx.trycloudflare.com)
vsphone set-webhook <URL|off>     # configura ou desativa o Webhook do Discord (fora do setup padrão)
vsphone install-arceus --scan-downloads  # instala o .apk mais recente de /sdcard/Download/ (ou --apk / --url)
vsphone optimize                  # reaplica pacote de RAM (ou --restore para reverter)
vsphone update                    # git pull --ff-only + atualiza Lua/FFlags + reinicia watchdog
```

---

## 4. Press and Hold automático no Mac

Quando o watchdog na VM detecta `challengedByGcs` / `CaptchaV2` nos logs do Roblox, ele chama `POST /api/mac_challenge/request` no Painel VSPhone do Mac (`:8788`). O painel abre `/Applications/Roblox.app` com o cookie da conta e usa o mesmo helper nativo do projeto CONTROLE VSPHONE: captura da janela com ScreenCaptureKit, reconhecimento do botão com Vision e mouse HID via CoreGraphics. O helper mantém o botão pressionado e acompanha o preenchimento visual, com limite de 25 segundos por interação e até 3 tentativas. A confirmação de entrada continua dependendo dos logs do jogo; só então o Mac fecha e libera a VM para reabrir o Blox Fruits.

No Mac, instale os Command Line Tools (`xcode-select --install`, caso ausentes) e execute na raiz do projeto:

```bash
python3 -m panel.challenge
```

O comando compila `panel/press_hold.swift` em `panel/data/native/press-hold` e consulta as permissões sem clicar na tela. Autorize **Acessibilidade** e **Gravação de Tela** em Ajustes do Sistema > Privacidade e Segurança para o aplicativo/terminal que executa o painel; reinicie esse aplicativo após conceder acesso. Se faltar permissão, o job informa a falha antes de limpar a sessão ou abrir o Roblox. As contas continuam sendo processadas uma por vez.

---

## 5. Criador de Contas Roblox + Piloto Semi-Auto no Chrome + Barra Flutuante no Mac

O Painel VSPhone (`:8788`) inclui um criador integrado (100% Python stdlib + extensão Chrome MV3 + barra flutuante nativa Swift `NSPanel`/`WKWebView` sempre no topo sobre o seu navegador):

1. Clique em **Barra Flutuante** no topo do Painel (`http://127.0.0.1:8788/`) ou dê duplo clique em `BARRA CRIADOR ROBLOX.command`.
2. **(Para habilitar o Piloto Semi-Auto, capturar `.ROBLOSECURITY` automaticamente e apagar cookies sem logout no Chrome):** abra `chrome://extensions`, ative **Modo do desenvolvedor**, clique em **Carregar sem compactação** e selecione a pasta `panel/chrome_extension/` (se já tinha carregado antes, clique no botão **Recarregar** da extensão para ativar a v2.0.0). O Painel grava automaticamente `panel/chrome_extension/bridge_config.json` (no `.gitignore`) com o token local.
3. Na aba **Criador & Contas Novas**, importe sua fila de e-mails (colando texto, enviando `.xlsx`/`.csv`/`.txt`, ou em 1 clique a partir da fila local do Mac).
4. **Modo Piloto Semi-Auto (recomendado):** clique em **Iniciar Piloto Auto** na Barra Flutuante, no Painel ou no ícone da extensão no Chrome:
   - A extensão limpa cookies locais do Roblox **sem chamar logout**, abre `https://www.roblox.com/CreateAccount`, preenche data de nascimento, usuário (trocando automaticamente se estiver ocupado) e senha e envia o cadastro.
   - Quando aparecer CAPTCHA / FunCaptcha, o piloto pausa e avisa no banner da aba para você resolver direto no navegador (ele nunca interage com desafios anti-bot).
   - Assim que o login concluir, o `.ROBLOSECURITY` é capturado automaticamente; se **Vincular e verificar e-mail via IMAP** estiver marcado, o piloto abre `/my/account#!/info`, preenche o e-mail da fila, aguarda o link/código via IMAP (`smakmail`/`plovmail`) e conclui a verificação.
   - A conta é salva **direto em `estoque`** (pronta para `vsphone login --from-panel`), os cookies locais são limpos sem logout e o próximo cadastro da fila abre automaticamente.
5. **Modo manual/assistido:** todos os botões de cópia, **Ler IMAP**, **Apagar Cookies** e **Concluir e Próxima Conta** continuam funcionando normalmente na Barra Flutuante e no Painel.

---

## 6. Segurança de credenciais no GitHub

Os arquivos sensíveis estão todos no `.gitignore` e **nunca** vão para o GitHub:
- `panel/data/` (SQLite `accounts.sqlite3` e `sync_token.txt`)
- `panel/importar_clones/` (seus `.txt` de clones, `importados/` e `erros/`)
- `monitor_termux.json`, `data/` e `*.apk`

---

## 7. Testes locais

```bash
python3 -m unittest discover -s tests -v
```
