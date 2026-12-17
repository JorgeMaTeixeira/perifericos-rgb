# Periféricos RGB (Linux)

Aplicação desktop nativa em tema escuro (**PySide6**) para controlar a iluminação RGB, bateria e automação de periféricos em Linux sem depender de browsers WebHID nem de software Windows:

- **Keychron V6 Max (VIA v12):** controlo de efeitos, brilho, velocidade, cor, perfis rápidos, gravação na EEPROM e ligação automática via **2.4G (`Keychron Link`)** ou **USB-C**.
- **Glorious Model I 2 Wireless:** leitura passiva da percentagem de bateria, deteção imediata de ligação/desligamento do cabo USB-C (via Netlink `udev` e `QSocketNotifier`, mantendo o *receiver* 2.4G aberto para captar o primeiro pacote pós-carga) e controlo de efeitos RGB, brilho, velocidade, DPI/polling e cor via **2.4G** ou **USB-C**.
- **REDMI Headphones Neo (Bluetooth RFCOMM + PipeWire):** controlo de **ANC** (Desligado / Cancelamento de Ruído / Transparência), **Equalizador (EQ)**, **Perfis Rápidos**, **Ligação Dupla (Dual-Device)**, leitura/histórico de bateria, atalho na bandeja (*system tray*) e troca de codec/perfil **PipeWire** (`A2DP SBC / SBC-XQ` ↔ `HFP mSBC`).
- **Anker PowerConf C200 (UVC Extension Unit 6 + V4L2):** controlo de **Campo de Visão (FOV: 65° / 78° / 95°)**, **Padrão do Microfone** (Direcional 90° / Omnidirecional 360°), **HDR**, **Espelhamento Horizontal**, **Perfis Rápidos**, seleção de **Resolução / Formato / FPS (V4L2)**, todos os **controlos V4L2 padrão** (Zoom/Pan/Tilt, Foco, Exposição, Anti-cintilação, Balanço de Brancos e Imagem), atalhos na bandeja, deteção USB automática (`udev`) e reposição de fábrica.
- **Automação Silenciosa (`systemd --user`):** cálculo solar offline (nascer/pôr do sol) e deteção de bloqueio de ecrã GNOME via D-Bus para ligar/desligar as luzes automaticamente.

---

## Requisitos

- Linux com **Python 3.10+** (compilado com suporte `AF_BLUETOOTH` / `BTPROTO_RFCOMM`) e **PySide6**
- **PyGObject** (`python3-gi`) para comunicação D-Bus nativa: deteção de bloqueio de ecrã e inibição de suspensão/shutdown no serviço de automação, e eventos de ligação/bateria do BlueZ (`org.bluez`) sem *polling* de subprocessos. Sem ele a app e o serviço continuam a funcionar (com fallback para `bluetoothctl` / `gdbus`), mas o serviço perde a reação à suspensão/shutdown.
- **BlueZ** (via D-Bus `org.bluez`, com fallback `bluetoothctl`) e **PipeWire / PulseAudio** (`pactl`) para os **REDMI Headphones Neo**
- Regras `udev` para o **Keychron** (`idVendor == "3434"`) e o **Glorious Model I 2** (`idVendor == "093a"`):
  - leitura/escrita em `/dev/hidraw*` (enviar comandos e ler a bateria);
  - leitura em `/dev/input/event*` (saber quando o teclado ou o rato acordam).

Regras em `/etc/udev/rules.d/99-perifericos-rgb.rules` (o `install.sh` cria-as):

```udev
KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="3434", MODE="0660", TAG+="uaccess"
KERNEL=="hidraw*", SUBSYSTEM=="hidraw", ATTRS{idVendor}=="093a", MODE="0660", TAG+="uaccess"
KERNEL=="event*", SUBSYSTEM=="input", ATTRS{idVendor}=="3434", TAG+="uaccess"
KERNEL=="event*", SUBSYSTEM=="input", ATTRS{idVendor}=="093a", TAG+="uaccess"
```

Recarregar regras:

```bash
sudo udevadm control --reload-rules && sudo udevadm trigger
```

> **Nota de privacidade (regras `event*`):** estas duas regras deixam qualquer programa da tua sessão ler as teclas e os movimentos destes dois dispositivos, coisa que normalmente exige o grupo `input` ou root. A app e o serviço só as usam para saber *que* houve atividade (nunca leem *quais* teclas), porque é a única forma de reagir ao acordar em 2.4G sem interrogar o teclado periodicamente, o que o impediria de dormir e gastaria bateria. Se não quiseres esta permissão, remove as duas linhas `event*`: tudo continua a funcionar, mas as luzes e a bateria só são atualizadas nas verificações periódicas.

---

## Instalação rápida

```bash
chmod +x install.sh
./install.sh
```

O script instala as dependências (PySide6 e PyGObject), configura as regras `udev`, cria o atalho no menu de aplicações e ativa o serviço silencioso `systemd --user`.

Depois de atualizar o código, reinicia o serviço e a app para usarem a versão nova:

```bash
systemctl --user restart keychron-rgb-auto.service
```

---

## Como usar manual / terminal

```bash
python3 app.py
```

Só corre uma instância de cada vez: abrir a app com ela já aberta (por exemplo minimizada na bandeja) apenas mostra a janela existente.

O menu da bandeja tem comandos para ligar/desligar as luzes de cada dispositivo e dois comandos **Teclado + Rato** que ligam ou desligam ambos de uma vez.

---

## Automação: como decide

O serviço `keychron-rgb-auto.service` (`automation.py --daemon`) aplica, por esta ordem:

1. **Ecrã bloqueado** (se "Desligar ao bloquear" estiver ativo): luzes apagadas. Ao desbloquear voltam ao que estava antes.
2. **Override manual:** ligar/desligar as luzes, mudar o efeito, aplicar um perfil ou ajustar brilho/velocidade/cor na app cria um override que vale até à próxima transição dia/noite. Enquanto existir, o serviço só garante que as luzes estão ligadas ou desligadas e não impõe o perfil noturno. O override é por dispositivo: mexer no teclado não altera o que a automação faz ao rato, e vice-versa. No teclado fica também guardado o que escolheste (efeito, brilho, velocidade e cor), para o serviço repor essas luzes depois de um bloqueio de ecrã, de uma suspensão ou de o teclado voltar apagado de uma reconexão 2.4G.
3. **Noite** (pôr do sol em Maia ou horário fixo): aplica o "Perfil noite" e grava-o na memória do teclado.
4. **Dia:** apaga as luzes, se "Desligar de dia" estiver ativo.

Notas de comportamento:

- **Rato em 2.4G / USB-C:** o rato repõe sozinho a iluminação quando acorda. O serviço só reenvia um comando quando este foi enviado com o rato parado (pode não ter chegado), ao primeiro movimento seguinte. Na app, o descritor do *receiver* 2.4G permanece aberto mesmo durante o carregamento por USB-C, permitindo reagir de imediato ao desligar do cabo e captar a primeira leitura de bateria em 2.4G sem janela cega.
- **Teclado em 2.4G:** com o teclado a dormir os comandos dão *timeout*; o serviço volta a tentar quando deteta uma tecla.
- **Bateria:** no separador Automação definem-se o limite do aviso de bateria fraca e a poupança RGB (limite e brilho máximo). A bateria é lida pela app; o serviço usa essas leituras e ignora as que tenham mais de 6 horas.

---

## Nota sobre VIA por 2.4G no Keychron V6 Max (`2025q3`)

Na branch `2025q3` de `Keychron/qmk_firmware`, o ficheiro `keyboards/keychron/common/wireless/wireless.c` tinha dois impedimentos no handler `EVT_RAW_HID`:

1. O bloco estava protegido por `#if defined(RAW_ENABLE) && defined(WILRESS_RAW_ENABLE)` (typo não definido).
2. A chamada interna usava `via_raw_hid_receive(...)` em vez de `raw_hid_receive(...)`.

Ao corrigir para:

```c
#if defined(RAW_ENABLE)
            case EVT_RAW_HID:
#    ifdef VIA_ENABLE
                raw_hid_receive(RAW_HID_SRC_WIRELESS, event.params.raw_hid_data, 32);
#    else
                kc_raw_hid_rx(RAW_HID_SRC_WIRELESS, event.params.raw_hid_data, 32);
#    endif
                lpm_timer_reset();
                break;
#endif
```

e com o dongle **Keychron Link (`3434:d030`)** na versão **`d.3.0`** + módulo wireless **`0.2.4`**, o protocolo VIA passa a responder diretamente em modo 2.4 GHz.

---

## Estrutura do Projeto

- `app.py` — Janela principal (`PySide6`), separador do teclado, bandeja do sistema (*system tray*), automação e instância única.
- `via_hid.py` — Protocolo VIA/QMK por HID para o **Keychron V6 Max**.
- `glorious_hid.py` & `mouse_tab.py` — Protocolo HID e separador do **Glorious Model I 2 Wireless**.
- `redmi_bt.py` & `headphones_tab.py` — Cliente RFCOMM, ligação/bateria BlueZ via D-Bus, integração `pactl` e separador dos **REDMI Headphones Neo**.
- `anker_uvc.py` & `webcam_tab.py` — Cliente UVC Extension Unit 6 + V4L2 via `ioctl` e separador da **Anker PowerConf C200**.
- `battery_log.py` & `battery_dialog.py` — Histórico de bateria persistente e gráfico de autonomia.
- `battery_logic.py` — Regras de bateria partilhadas pela app e pelo serviço (avisos, poupança RGB, validade das leituras).
- `task_queue.py` — Fila que executa comandos HID/Bluetooth fora da thread da interface, pela ordem pedida.
- `shared_utils.py` — Bloqueio por dispositivo entre a app e o serviço, escrita atómica de JSON (com supressão de escritas sem alteração) e deteção de dispositivos de entrada.
- `automation.py` — Cálculo solar, serviço de automação, monitorização GNOME D-Bus e notificações de bateria.
- `tests/` — Testes automáticos sem hardware.

---

## Testes

Os testes usam dispositivos falsos e ficheiros temporários: não tocam no teclado, no rato, nos auscultadores nem nos ficheiros de estado reais.

```bash
python3 -m unittest
```

---

## Protocolo Bluetooth dos REDMI Headphones Neo

Os **REDMI Headphones Neo** utilizam **Bluetooth Classic RFCOMM** no **Canal 6** (UUID `0000fd2d-0000-1000-8000-00805f9b34fb`) com enquadramento binário `FE DC BA <flag> <opcode> <len:2B> <payload> EF` (protocolo Xiaomi/JieLi RCSP):

- **`0x02`** — Informação do dispositivo e percentagem de bateria (com fallback passivo para o BlueZ via D-Bus `org.bluez.Battery1` / `bluetoothctl`).
- **`0x08`** — Modo de controlo de ruído (`0x00` Desligado, `0x01` Cancelamento de Ruído, `0x02` Transparência).
- **`0xF2` / `0xF3`** — Leitura e escrita de atributos:
  - `0x0007`: Equalizador (`0x15` Som Balanceado, `0x05` Melhorar Graves, `0x06` Melhorar Agudos, `0x01` Melhorar Voz, `0x0A` Personalizado).
  - `0x000B`: Estado atual de ANC.
  - `0x0004`: Ligação dupla (*Dual-Device*).

> **Nota (*Dual-Device*):** o canal RFCOMM 6 aceita apenas uma ligação de controlo de cada vez. Se a app *Xiaomi Earbuds* no telemóvel estiver ativa a segurar o canal, a app no Linux mostra o estado e continua a ler a bateria via BlueZ.

---

## Créditos

- Protocolo HID do Glorious Model I 2 Wireless baseado na documentação da comunidade: [`Krodity/glorious-i2`](https://github.com/Krodity/glorious-i2) e [`tvollstaedt/glorious-i2-battery`](https://github.com/tvollstaedt/glorious-i2-battery).
- Protocolo UVC Extension Unit 6 da Anker PowerConf C200 baseado nos projetos da comunidade: [`erans/anker-powerconf-c200-linux-tools`](https://github.com/erans/anker-powerconf-c200-linux-tools) e [`upgreydd/anker-c200-linux`](https://github.com/upgreydd/anker-c200-linux).

---

## Protocolo UVC da Anker PowerConf C200 (`291a:3369`)

A **Anker PowerConf C200** expõe os controlos proprietários (exclusivos do AnkerWork no Windows/macOS) através da **UVC Extension Unit 6** (`{41769ea2-04de-e347-8b2b-f4341aff003b}`) via `UVCIOC_CTRL_QUERY`, com payloads de 60 bytes modificados por *read-modify-write*:

- **`0x10` (Enquadramento / Microfone):** bytes `2..3` (LE) definem o **FOV** (`65`, `78`, `95`) e bytes `5..6` (LE) definem a captação do **microfone** (`90` direcional / `0` omnidirecional).
- **`0x11` (Espelho Horizontal):** byte `0` (`0` / `1`).
- **`0x13` (HDR):** byte `0` (`0` / `1`). O firmware devolve sempre `1` na leitura mesmo após desligar, pelo que a aplicação guarda a preferência localmente em `webcam_state.json`.
- **`0x0d` (Reposição de Fábrica):** `[0x01, 0x01, 0x00, ...]` repõe os padrões e reinicia o dispositivo USB.

> **Nota sobre Exposição Automática:** a C200 arranca em modo automático (`value = 0`), mas o menu V4L2 apenas anuncia *Manual Mode*. Ao sair do modo automático, voltar a ativá-lo requer desligar e voltar a ligar o cabo USB ou usar *Repor de Fábrica* — a interface pede confirmação antes dessa alteração.
>
> **Nota sobre Resolução e Formato (V4L2):** o seletor de resolução (`VIDIOC_S_FMT` / `VIDIOC_S_PARM`) define o formato por defeito do dispositivo quando nenhuma outra app está a capturar vídeo (`EBUSY` se estiver ocupada). Aplicações como Chrome, Zoom ou OBS negociam o seu próprio formato ao iniciar o stream.
