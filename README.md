# vsphone-termux

Provisionamento e watchdog 100% em **Termux** para VMs **VSPhone** (Android 10 via `/system/bin/vu` ou Android 12 via `su`), pensado para rodar **1 conta por VM** com pacote completo de redução de RAM, download/instalação do Arceus X, login por cookie `.ROBLOSECURITY`, key individual do Banana Hub por VM e sincronização com o painel do Mac (porta `8787` via Tailscale) + Discord Webhook.

Sem dependências externas: usa apenas Python 3 padrão do Termux.

---

## Setup de uma VM VSPhone nova (1 comando)

No Termux da VM nova (com root habilitado):

```bash
pkg update -y && pkg install -y git python && git clone https://github.com/<SEU_USUARIO>/vsphone-termux.git ~/vsphone-termux && cd ~/vsphone-termux && bash bootstrap.sh
```

O `bootstrap.sh` instala os comandos globais `vsphone` e `watchdog-vs` e já abre o wizard interativo (`vsphone setup`) que configura na sequência:
1. Label da VM (`VSPHONE_01`, `VSPHONE_02`, ...), URL/token do painel no Mac (`:8787` via Tailscale) e Webhook Discord (opcional).
2. Download e instalação do **Arceus X** a partir de `https://gofile.io/d/G4ADIkEC` (com detecção automática do pacote instalado e fallback para APK local em `/sdcard/Download/`).
3. Login na conta Roblox via cookie `.ROBLOSECURITY` (validado na API oficial antes de gravar no WebView + `appStorage.json` + `prefs.xml`).
4. Instalação do script padrão do **Banana Hub** em `/sdcard/Arceus X/Autoexec/text.txt` com a key única daquela VM.
5. Aplicação do pacote completo de otimização de RAM (`lua/ClientAppSettings.json`, `lua/00_lite_optimizer.lua` com 3D OFF + FPS 12 pós-boot, `lua/watchdog_telemetry.lua`, desativação de `:personaIsolate`/`:isolate` e debloat seguro incluindo GMS + os 4 providers dependentes juntos).
6. Inicialização do watchdog em background.

---

## Comandos do dia a dia no Termux

```bash
# Checar saúde da VM (root, Arceus X, key, FFlags e ping no painel do Mac)
vsphone doctor

# Iniciar / parar / ver status e logs do watchdog
vsphone start
vsphone stop
vsphone status
vsphone logs -f

# Trocar conta por cookie (.ROBLOSECURITY)
vsphone login

# Trocar a key do Banana Hub desta VM (ou ver mascarada)
vsphone set-key
vsphone set-key --show

# Instalar ou atualizar o Arceus X (Gofile, URL direta ou APK já baixado)
vsphone install-arceus
vsphone install-arceus --apk /sdcard/Download/ArceusX.apk
vsphone install-arceus --scan-downloads

# Reaplicar ou reverter otimizações de RAM
vsphone optimize
vsphone optimize --wm-size 540x1170 --wm-density 160
vsphone optimize --restore

# Atualizar todas as VMs puxando do GitHub (sem conflito com config/secrets locais)
vsphone update
```

---

## Integração com o Mac (porta 8787) e Verificação Humana

- **Telemetria em tempo real**: envia progresso (Level, Raça, Estilo de Luta, Frutas/Itens míticos e lendários, Beli, Fragmentos, Sea) para `POST http://<IP-TAILSCALE-MAC>:8787/api/telemetry/sync` com o token em `data/sync_token.txt`.
- **Desafio de verificação (`challengedByGcs` / `CaptchaV2`)**: este repositório **não inclui automação para resolver ou clicar em CAPTCHA/Press & Hold**. Quando o watchdog detecta um desafio nos logs do Roblox, ele envia `POST /api/mac_challenge/request` com `"manual_challenge": true` (para abertura do `/Applications/Roblox.app` no Mac com o cookie da conta, permitindo concluir a verificação manualmente na tela) e notifica via console/Discord. Assim que o Mac reporta conclusão, a VM reabre o Blox Fruits automaticamente.

---

## Segurança de credenciais no GitHub

Os arquivos sensíveis e específicos de cada VM estão no `.gitignore` e **nunca** são versionados:
- `monitor_termux.json` (gerado a partir de `monitor_termux.example.json`)
- `data/` (`sync_token.txt`, `webhook_url.txt`, logs e status)
- `*.apk`
- As keys do Banana Hub ficam apenas em `/sdcard/Arceus X/Autoexec/text.txt` dentro da VM.
- Cookies `.ROBLOSECURITY` nunca são salvos em arquivos do repositório.

---

## Testes locais (sem precisar da VM)

```bash
python3 -m unittest discover -s tests -v
```
