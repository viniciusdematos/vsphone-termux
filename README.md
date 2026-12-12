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

Um único comando no Termux:

```bash
pkg update -y && pkg install -y git python && git clone https://github.com/viniciusdematos/vsphone-termux.git ~/vsphone-termux && cd ~/vsphone-termux && bash bootstrap.sh
```

O `bootstrap.sh` instala os comandos globais `vsphone` e `watchdog-vs` e abre o wizard (`vsphone setup`):
1. Configura `vm_label` (`VSPHONE_01`, `VSPHONE_02`...), URL do Painel VSPhone (`http://<IP-TAILSCALE-MAC>:8788/api/telemetry/sync`), token `panel/data/sync_token.txt` e Discord Webhook (opcional).
2. Instala o **Arceus X** detectando automaticamente o `.apk` colocado em `/sdcard/Download/` (ou aceitando caminho manual / URL direta `.apk`), detectando o pacote recém-instalado e salvando em `monitor_termux.json`.
   *(Nota: a API pública do Gofile agora retorna `401 error-notPremium` para contas gratuitas; por isso o fluxo padrão é baixar o `.apk` para `/sdcard/Download/` na VM e instalar via `vsphone setup` ou `vsphone install-arceus --scan-downloads`.)*
3. Loga a conta no Arceus X **puxando automaticamente o próximo clone livre do Painel VSPhone** (sem precisar colar cookie na mão no Termux; já marca `vm_label` e muda o status para `upando`), ou aceita cookie manual.
4. Instala o script padrão do **Banana Hub** em `/sdcard/Arceus X/Autoexec/text.txt` com a key individual daquela VM.
5. Aplica o pacote completo de otimização de RAM (`lua/ClientAppSettings.json`, `lua/00_lite_optimizer.lua` com 3D OFF + FPS 12 pós-boot, `lua/watchdog_telemetry.lua`, desativação de `:personaIsolate`/`:isolate` e debloat seguro com GMS + os 4 providers juntos).
6. Inicia o watchdog em background.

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
vsphone install-arceus --scan-downloads  # instala o .apk mais recente de /sdcard/Download/ (ou --apk / --url)
vsphone optimize                  # reaplica pacote de RAM (ou --restore para reverter)
vsphone update                    # git pull --ff-only + atualiza Lua/FFlags + reinicia watchdog
```

---

## 4. Handoff manual no Mac quando houver verificação

Este repositório **não inclui automação para resolver ou clicar em CAPTCHA/Press & Hold**. Quando o watchdog na VM detecta `challengedByGcs` / `CaptchaV2` nos logs do Roblox, ele chama `POST /api/mac_challenge/request` no Painel VSPhone do Mac (`:8788`). O servidor no Mac abre `/Applications/Roblox.app` com o cookie da conta, exibe uma notificação macOS para você concluir a verificação manualmente na tela, aguarda passivamente a confirmação de entrada nos logs do Roblox, fecha o Roblox no Mac e libera a VM para reabrir o Blox Fruits.

---

## 5. Segurança de credenciais no GitHub

Os arquivos sensíveis estão todos no `.gitignore` e **nunca** vão para o GitHub:
- `panel/data/` (SQLite `accounts.sqlite3` e `sync_token.txt`)
- `panel/importar_clones/` (seus `.txt` de clones, `importados/` e `erros/`)
- `monitor_termux.json`, `data/` e `*.apk`

---

## 6. Testes locais

```bash
python3 -m unittest discover -s tests -v
```
