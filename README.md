# LiveFrame ECS

## V2.5 · ajustes do primeiro evento real (Ferrari, 07/12/2026)

Versão do app depois do evento Ferrari (no Hub: "LiveFrame V2.3 · ajustes"; o número do app segue 2.4 → 2.5).

1. **Internet lenta não segura mais a câmera.** Antes, o envio para a galeria rodava na mesma fila que recebe a câmera: com a internet do celular, cada foto levava até 25 s para subir e, nesse tempo, nada novo entrava. Agora são duas filas: *câmera → Mac* (roteador, sem internet) roda sempre na hora; *Mac → galeria / SMS* roda à parte. O selo do topo mostra só o lado da internet: *Online ✓*, *Sending 12 to the gallery · ~3 min*, *Slow internet · 12 waiting* (mais de 8 s por foto), *Upload failing* ou *Offline*. Na tela do evento, a fila mostra também segundos por foto e KB/s. O envio de cada foto espera até 90 s sem dados (antes 25 s, que em 4G fraco virava tentativa infinita).
   - *Versão leve primeiro, alta depois*: avaliado e não feito. A foto que vai para a galeria já é a versão web (2048 px, ~1 MB); o original da câmera nunca sai do Mac. Uma segunda subida "em alta" dobraria o uso da internet e pediria mudança no Hub.
2. **Vídeo não trava nada.** Arquivo de vídeo (MP4/MOV/MXF) vai direto para `video/` sem ser lido (antes o app calculava o hash do arquivo inteiro, GBs, segurando as fotos de trás). Não conta como falha nem como foto faltando. Causa provável das fotos antes do vídeo: a A7 III interrompe o envio quando começa a gravar, e a foto que estava indo fica "falha" na câmera (ver item 3).
3. **Fotos que não chegaram.** A A7 III (firmware 4.04) não reenvia sozinha uma foto cuja transferência caiu no meio: marca como falha e segue. O app agora:
   - guarda o nome de toda transferência cortada (servidor FTP → `interrupted` no `state.sqlite` do evento, e no log: `camera transfer of DSC… was cut off`);
   - acha os buracos na numeração (DSC00123 … DSC00242), juntando o que já entrou, o que está chegando, RAW ignorados e repetidos;
   - mostra na tela do evento: **"120 photos didn't arrive from the camera (DSC00123 to DSC00242)"** + o passo único na câmera (*MENU → Network → FTP Transfer Func. → FTP Transfer → Target Group: All · Transfer Target: Not Transferred → OK*). A câmera manda só o que falta e o aviso some sozinho quando as fotos entram.
   - Foto apagada na câmera também deixa buraco: *Deleted on the camera? Hide this* esconde a lista atual (buraco novo volta a aparecer). Salto maior que 999 números (outro cartão) não conta.
   - O app não consegue puxar foto da câmera: no FTP é a câmera que envia.
4. **Mais de um destinatário.** No New / Edit event: vários celulares e emails (*+ Add another mobile / email*, até 10 de cada). Link da galeria, avisos de hora em hora e *Send update now* vão para todos. Na tela do evento, *+ add someone*: ao salvar com gente nova num evento ao vivo ou pausado, o app pergunta se manda o link da galeria só para os novos. Eventos antigos continuam com o número/email que tinham.
5. **Tratamento.**
   - **Auto conservador e medido com o Look.** Causa do "Auto estourando": o Auto media a foto da câmera e a LUT entrava depois clareando de novo (um somava com o outro). Agora o Auto mede o resultado já com o Look do evento e protege as altas luzes: se o resultado estourar mais do que a foto já estourava, tira o Whites, baixa a exposição e recupera Highlights até parar de estourar.
   - **Detail:** *Clarity* (contraste local, −100 a +100) e *Sharpness* (0 a 100, aplicada no tamanho final da foto, nunca na assinatura). Com os 10 de antes, o painel fica no nível do painel básico do Lightroom. Curva: não entrou (Contrast + Whites/Blacks + Highlights/Shadows cobrem; fica para depois se fizer falta).
   - Editor pronto: avaliado e descartado (os prontos tratam só a prévia no navegador, não usam o Look e têm licença paga).
6. **Presets num dropdown.** No painel da foto: *Preset* [lista] *+ Save*. A lista mostra "1 · Dark booth"…; escolher aplica na foto aberta; teclas 1–9 continuam. *Manage presets* (apagar) segue embaixo dos sliders.

7. **Textos da tela sem termo técnico (volta da conferência).** Evento antigo, de antes dos Looks: *"This event keeps the look it was created with"* (antes aparecia o nome do .cube e da assinatura). Look sem os arquivos no Mac: *"Not ready yet"* (antes *"file missing"*); no Mac do Levi os Looks ECS Clean e ECS Neutral têm os arquivos e aparecem normais. O "file missing" dos prints anteriores era só do ambiente de print, sem os arquivos de assinatura.

Rotas novas: `POST /api/events/<e>/missing-hide`; `POST /api/events/<e>/notify` aceita `{"kind": "start", "to": [...]}`; `GET /api/state` traz `upload` (`queue`, `per_photo`, `kbps`, `eta`, `state`); o resumo do evento traz `missing`, `client_mobiles`, `client_emails`.

## V2.4 · LiveTake: vídeo curto ao vivo, até 30 s (04/12/2026)

Produto separado do LiveFrame (que continua só foto): mesma app, tela própria. Na tela do evento, botão **🎬 LiveTake**.

**Antes do evento (Setup do LiveTake):** template *Clean cuts* (o único desta rodada), a trilha licenciada (arrastar o M4A/MP3/WAV; o app não traz música), o título do começo (padrão: nome do evento), as 2 linhas do cartão final (padrão: cliente + Eleven Creative Studio) ou um PNG de cartão final, e *Use the event Look* (LUT + assinatura vertical do evento; liga/desliga). O BPM é lido da trilha; dá para digitar se preferir.

**No evento:**
1. Copiar poucos clipes curtos do cartão/SSD para a pasta de clipes (*Show clips folder*) ou *Add clips*.
2. Cada clipe é preparado sozinho (cópia leve + leitura de movimento) e a prévia sai quando todos estão prontos.
3. Ajustar se quiser: ↑ ↓ (ordem), o slider (onde o clipe começa; *Auto start* volta ao automático), *Left / Center / Right* (o pedaço do quadro horizontal que fica no 9:16), *Remove* / *Put back*. Cada mudança refaz a prévia.
4. **Approve & export** → o arquivo final 1080×1920 (H.264, AAC) é feito em segundo plano e fica no Mac: `work/<evento>/livetake/<evento>-livetake.mp4` (*Show in Finder*). Nada vai para o cliente: a galeria do Hub ainda só aceita foto.

**Como monta:** ordem pela hora de gravação (nomes numerados `01_…`, `2-…` seguem o número); a trilha começa na primeira batida e todo corte cai numa batida; cada plano tem de 1 a 6 s (em blocos de 2 batidas), o vídeo inteiro (com 2 s de cartão final) tem no máximo 30 s; o trecho de cada clipe é o do meio, puxado para onde há mais movimento, sem o começo/fim tremido. Poucos clipes = vídeo mais curto (e não planos lentos): para 30 s, uns 5 a 7 clipes de 6 s ou mais.

**LiveFrame primeiro:** todo ffmpeg do LiveTake roda com prioridade baixa (`nice`), um clipe por vez, prévia pequena (360×640) e o final numa fila própria. No Mac usa a decodificação e o encoder de vídeo do próprio chip (VideoToolbox), com volta automática para o modo normal se falhar.

**Tempos:** a tela mostra *Times on this Mac* (clipe pronto, prévia, arquivo final) e grava em `work/<evento>/livetake/timings.log`. O autoteste do build (`Montar LiveFrame.command`) também imprime `livetake ok (2 clips 4K → preview X s, final Y s …)`.

**Limites desta rodada:** 1 template; só 9:16; sem som ambiente dos clipes (a trilha cobre tudo); sem legenda; sem tracking automático (só Left/Center/Right); sem upload para a galeria. Clipe em S-Log/HLG com a LUT de foto fica com cor errada: para o LiveTake, gravar em perfil padrão ou desligar o Look. RAW de vídeo não.

Rotas novas: `GET /api/events/<e>/livetake`, `POST /api/events/<e>/livetake/{setup,edit,approve,retry,open-folder,add-clip}`, `POST /api/livetake/music`, `GET /livetake/<e>/{preview,final}.mp4` (com Range), `GET /livetake-thumb/<e>/<clipe>`.

## V2.3.1 · Auto que lê a foto e miniaturas que não ficam pretas (04/12/2026)

- **Auto lê a própria foto.** A exposição agora é medida como um fotômetro (média logarítmica da luz): foto escura sobe para um meio saudável mesmo com abajur ou janela no quadro; foto bem exposta fica com Exposure 0; foto clara só desce se estiver estourada de verdade (no máximo −0,6 EV).
- **Balanço de branco pequeno e por foto.** Só contam os tons quase cinza (parede, camisa, chão), nunca pele, madeira ou cor de marca, e nada estourado. Temperature tira só parte da luz quente/fria (o ambiente mantém um pouco do clima) e Tint só o verde/magenta que sobra depois do verde natural da luz quente, então sala quente não fica rosa. Limites suaves: Temperature até ±18 (o slider mostra até ±42) e Tint até ±8 (±28); cada foto ganha o seu valor, não um valor fixo. Foto sem nada cinza (palco todo azul) usa a foto inteira com metade da força.
- **Miniaturas da aba Rejected (e das outras) não ficam pretas.** Duas causas: (1) quando a grade redesenhava enquanto as miniaturas ainda carregavam, o navegador pedia a mesma miniatura de novo e dois pedidos escreviam o mesmo arquivo temporário: um falhava e a miniatura virava um quadrado preto; (2) a grade reiniciava as miniaturas a cada foto nova. Agora um pedido por arquivo (os outros esperam e reaproveitam), arquivo temporário próprio, a grade mantém as miniaturas que já estão carregando e pede de novo a que falhar. A foto da câmera é lida já reduzida (draft do JPEG), bem mais rápido em fotos de 24 MP.

## V2.3 · Looks opcionais, avisos no app, sem recap, apagar evento, fotos de outra câmera e painel de tratamento (04/12/2026)

- **Looks: LUT e assinatura opcionais.** No New Look / Edit Look, duas escolhas claras: *Color* = **No color change** ou **Use a LUT (.cube)**; *Signature* = **No signature** (primeira opção e padrão de Look novo), *Full frame* ou *Corner logo*. As caixas de arquivo só aparecem para o que está ligado. Look sem LUT e sem assinatura salva e funciona (só o tamanho vale). Já vem o Look **Original** (sem LUT, sem assinatura, 2048 px); Macs de antes recebem o Original uma vez (se for apagado, não volta).
- **Nada de "127.0.0.1 says"**: toda confirmação virou caixa do app (fundo escurecido, botão amarelo com verbo: *Send*, *Close event*, *Approve all*, *Delete*). Sucesso continua em toast.
- **Build recap saiu** da tela do evento (e a rota `POST /api/events/<e>/recap`). O LiveFrame é só foto. O comando `recap` do terminal e o ffmpeg dentro do .app ficam até a próxima rodada (só o autoteste do build usa).
- **Apagar evento**: menu **…** no card → *Delete…*. Evento ao vivo ou pausado pede para fechar antes. Padrão: *Remove from the app* (a galeria do cliente e as fotos no Mac ficam). Duas opções desmarcadas: *Also delete the client gallery (the link stops working)* e *Also delete the photos on this Mac*; marcando qualquer uma, aviso vermelho + digitar o nome do evento + *Delete for good*. Um evento novo com o mesmo nome nunca reaproveita a pasta antiga.
  - Apagar a galeria no Hub usa `POST /api/liveframe/delete` com a chave da galeria (`Bearer lf_…` → `{"deleted": true}`). **O Hub ainda não tem essa rota**: até ela existir, o app avisa e não apaga nada.
- **Add photos** (tela do evento e menu **…**): caixa para arrastar JPEGs ou *Choose photos…*, e *Show folder in Finder* (abre `work/<evento>/incoming`, a pasta que o app vigia para esse evento). Toda foto que cai ali entra no fluxo normal: To review → Look e ajustes → galeria → aviso de hora em hora. Funciona em evento ao vivo, pausado ou em rascunho (não em fechado).
  - Limites: só **JPEG** (HEIC/RAW: exportar como JPEG antes; RAW jogado na pasta vai para `skipped/` como hoje); até 80 MB por arquivo; a mesma foto duas vezes é ignorada (mesmo conteúdo); arquivo copiado no Finder com data antiga espera alguns segundos para terminar de copiar; na revisão a foto entra na ordem de chegada (não pela hora em que foi feita).
- **Auto corrigido**: não escurece mais foto bem exposta ou clara (antes um estande de parede branca levava −1,9 EV). Agora: só levanta foto escura, só baixa (no máximo −0,6 EV) a que está estourada de verdade, recupera Highlights, abre um pouco as Shadows, acerta Whites/Blacks, balanço de branco neutro pelos tons neutros da foto. Depois mede o resultado: se ficou mais escuro que o original, desfaz o que escureceu. Os sliders mostram o que mudou.
- **Painel de tratamento**: status no topo ("3 of 9 · Rejected") com **Approve (A)** e **Reject (X)** sempre visíveis; histograma ao vivo do que está na tela; sliders em **Light** (Exposure, Contrast, Highlights, Shadows, Whites, Blacks) e **Color** (Temperature, Tint, Vibrance, Saturation); preenchimento a partir do centro; Temperature azul→amarelo e Tint verde→magenta; duplo clique no slider ou no nome zera; valor digitável; **Copy / Paste** dos ajustes (C / V); *+ Save current as preset* e o preset ativo aparecem acima dos chips 1–9; atalhos num **?**. A prévia, o histograma e as miniaturas agora levam o perfil de cor da câmera (o que a tela mostra = o que o cliente recebe).
  - Ficam para a próxima rodada: Crop/Straighten, girar 90°, *Apply to selected* (vários de uma vez) e redo.

## V2.2.4 · apagar Looks (30/11/2026)

- **Delete** em cada Look: no card da aba Looks e dentro do Edit Look.
- Antes de apagar, uma confirmação com o nome e a miniatura do Look, avisando que não dá para desfazer. Nos Looks da casa (ECS Clean / ECS Neutral) aparece um aviso a mais: são Looks padrão e não voltam sozinhos.
- **Look de evento aberto não apaga**: se um evento ao vivo, pausado ou em rascunho usa o Look, a tela mostra quais eventos (com o status e o link Open) e pede para trocar o Look (Edit) ou fechar o evento antes. O app também recusa no servidor (`POST /api/looks/<look>/delete` → 400).
- **Evento fechado não muda**: continua abrindo, com as fotos como saíram; no lugar do nome do Look aparece "Look removed". Edit event sem escolher Look mantém o tratamento que o evento já tinha (antes, o Save perdia a LUT).
- **Arquivos**: o app apaga de `assets/` a LUT (.cube) e as assinaturas do Look, menos os arquivos que outro Look ainda usa ou que um evento (fechado) ainda aponta — assim o evento fechado continua abrindo e pode tratar foto que ficou na fila.
- O Look apagado some do New event e do Edit event. Sem nenhum Look, o New event pede para criar um (+ New Look) e o Create event fica desligado.
- Rota nova: `GET /api/looks/<look>/usage` (eventos abertos e fechados que usam o Look).

## V2.2.3 · vertical inteira, ajustes finos, Before / After e aviso por email (30/11/2026)

- **Foto vertical inteira**: no box de revisão, nas miniaturas e na prévia do ajuste, toda foto aparece inteira, centralizada sobre fundo escuro (sem corte). O zoom 100% (`F`) continua. A vertical aprovada sai inteira na galeria, com a assinatura vertical.
- **Ajustes mais finos**: cada slider vai de -100 a +100, de 1 em 1, numa curva suave perto do 0 (o +10 do Exposure é +0.02 EV). Valor ao lado de cada slider; com o slider em foco, seta = 1 passo, `Shift`+seta = 10; duplo clique zera só aquele. O valor gravado é o real, então os presets já salvos ficam com a mesma força.
- **Before / After**: botão no painel da revisão (fixa) e tecla `B` (segurar = espiar). Mostra o original da câmera sem ajuste e sem Look, com o selo "Before". Só para olhar: não muda o ajuste nem o que é aprovado; trocar de foto volta para a tratada. Rota `/before/<evento>/<foto>`.
- Foto nova nunca aparece como "Adjusted": o box limpa o ajuste da foto anterior antes de abrir a próxima.
- **Aviso por email**: no New event / Edit event, "Notify the client by" (SMS, Email ou SMS + Email; padrão SMS) e o campo "Client email". O email tem o mesmo conteúdo do SMS (link da galeria, aviso de hora em hora, Send update now) e é enviado **pelo Hub** (`POST /api/liveframe/notify`, com a chave da galeria; evento de Drive usa a ligação do app), com o remetente do Hub. Nenhuma chave de email no Mac. Setup → Notices → *Send test email* (vai para o email do estúdio configurado no Hub). O registro na tela mostra SMS e email juntos. Com "SMS", nada muda.

## V2.2.2 · revisão num box central + 100% para conferir foco (30/11/2026)

- **Clique numa foto** da grade: abre um box no centro da tela com a foto grande à esquerda e, à direita, Approve / Reject, Auto, Adjust e presets. O painel fixo ao lado da grade saiu.
- **Approve / Reject não fecha o box**: a próxima foto já abre. O box fecha só no ✕, com `Esc` ou clicando fora. Setas ‹ › (ou `←` `→`) navegam; contador "3 of 12".
- **Clique na foto grande** (ou `F`): 100% do original da câmera, para conferir o foco; mover o mouse percorre a foto; clique ou `Esc` volta. Sem o original no Mac, mostra a foto tratada. Rota `/original/<evento>/<foto>`.
- Na grade, `Enter` abre o box na foto selecionada. Atalhos de antes continuam (`A`, `R`, `E`, `1`–`9`, `Z`).
- Setup → Camera → A7 III: a dica "sends in batches" virou "Automatic Transfer: On · FTP Power Save: Off" (firmware 4.x manda cada foto na hora).

## V2.2.1 · foto nova sem ajuste + capa nos eventos (30/11/2026)

- **Toda foto nova abre como foi feita**: sliders em 0, sem Auto e sem preset. Ajuste de uma foto nunca passa para a próxima.
- **Preset vale só para a foto aberta** (clique ou `1`–`9`). Acabou o "preset ativo" da 2.2.0 (e a tecla `0` / *Off*); o chip do preset fica marcado só enquanto a foto aberta estiver com ele. Os presets continuam salvos no Mac. Um `adjust_presets.json` da 2.2.0 com `"active"` é ignorado.
- Foto aprovada com ajuste sai com o ajuste que recebeu. Look e assinatura continuam iguais para o evento todo.
- **Capa nos cards de Events**: colagem de até 4 fotos aprovadas/enviadas (já com Look e assinatura), sorteadas uma vez e guardadas em `work/<evento>/cover.json` (a capa não muda ao reabrir). Botão *Shuffle cover* (aparece ao passar o mouse) sorteia de novo. Miniaturas de 360 px em cache (`work/<evento>/.thumbs`). Evento sem foto aprovada mostra uma capa neutra com o nome. Funciona nos eventos que já existem.

## V2.2 · Quick fix na revisão, com presets por local (30/11/2026)

No painel da foto grande (To review / Rejected):
- **✨ Auto**: um clique acerta exposição, balanço de branco e contraste (preenche os sliders, dá para ajustar depois).
- **Adjust** (tecla `E`): Exposure, Contrast, Highlights, Shadows, Temperature, Saturation, com prévia na hora. **Reset** volta à foto como foi feita.
- A foto é tratada de novo a partir do original da câmera meio segundo depois do último ajuste (mesmo nome, mesmo lugar na fila). Ordem: ajuste → Look (LUT) → assinatura → tamanho.
- **Presets**: *Save as preset* com um nome ("Dark booth", "Bright aisle"…). Clique no preset ou tecla `1`–`9` aplica na foto aberta (desde a 2.2.1, só nela). Ficam no Mac (`adjust_presets.json`) e servem para qualquer evento; até 9.
- Atalhos: `A` aprova, `R` rejeita, `E` ajustes, `Z` desfaz (ajuste, rejeição, ou aprovação nos primeiros 5 s — a foto aprovada espera 5 s antes de ir para a galeria).
- Foto já aprovada não muda mais (o cliente pode já ter visto).

## V2.1.1 · galeria criada sozinha no Hub (30/11/2026)

- O Levi liga o app ao Hub **uma vez**: no Hub, Galleries → LiveFrame app → Connect LiveFrame; no app, Setup → 3 Gallery → cola a chave (`lfs_…`, fica no Keychain) → Connect.
- Daí em diante, cada **New event** cria a própria galeria no Hub (publicada, com link) e guarda a chave dela no Keychain. O fotógrafo não vê chave nenhuma.
- Sem internet na hora: o evento é criado igual e o app tenta criar a galeria de novo a cada minuto. As fotos esperam na fila.
- A chave por galeria (Edit → Advanced) continua funcionando como antes, só aparece quando o app não está ligado ao Hub.
- No Hub: rodar `supabase/migrations/109_liveframe_studio_link.sql` (repo ecs-hub) antes.

## V2.1 · Looks, setup guiado e SMS (30/11/2026)

- **Setup** (abre sozinho no primeiro uso): 4 passos com check verde. (1) **Camera**: abas A7 IV / A7 III com servidor, porta, usuário e senha (escondida, botão *Show*) e botões *Copy*; fica verde quando a câmera loga. (2) **Look**. (3) **Gallery**: Hub (padrão) ou pasta do Drive. (4) **SMS**: colar a chave da API do Quo uma vez (vai para o Keychain) e mandar um SMS de teste para o celular do Levi.
- **Looks**: preset com nome = LUT (.cube) + assinatura horizontal + vertical + estilo (*Full frame* / *Corner logo* / *No signature*) + tamanho. Arrastar os arquivos para o Look (ou *Choose file*): o app copia para `assets/` sozinho. Prévia antes/depois na horizontal e na vertical. Já vêm "ECS Clean" e "ECS Neutral" (usam `ECS_Clean_v1.cube`, `ECS_Neutral_identity.cube`, `ECS_signature_test_horizontal.png` e `_vertical.png` de `assets/`; se faltar um arquivo, o Look avisa qual).
- **New event** em 4 campos: Event name, Client, Look (com miniatura) e Client mobile (SMS). Em *Advanced*: curadoria (Review), tamanho (o do Look), galeria (Hub), chave do Hub, pasta/link do Drive. A chave do Hub pode entrar depois: as fotos esperam na fila.
- **SMS pelo Quo** do +1 (689) 361-0311 (sem WhatsApp): *Send gallery link* no começo, aviso automático de hora em hora quando há fotos novas aprovadas na galeria, e *Send update now*. Texto: "📸 {N} new photos from {event} are live: {link} — Eleven Creative Studio. Reply STOP to opt out." Registro de cada SMS (hora, número, status) na tela do evento (`work/<evento>/sms.log`).
- RAW (.ARW etc.) recebido aparece na tela: "RAW received: set the camera to RAW & JPEG, send JPEG only".

## App de Mac (LiveFrame.app) · instalar sem terminal

O LiveFrame.dmg é montado **no seu próprio Mac**, com um duplo clique (sem GitHub Actions, sem custo).

1. Ter a pasta do `liveframe-ecs` atualizada no Mac: `git pull` no `main` ou, sem git, GitHub → **Code → Download ZIP** e descompactar.
2. No Finder, dar **duplo clique em `Montar LiveFrame.command`**. Se o macOS disser que não pode abrir (acontece quando a pasta veio de um ZIP baixado): **botão direito → Abrir → Abrir**, só na primeira vez.
3. Abre uma janela do Terminal que faz tudo sozinha (não precisa digitar nada) em 4 passos: Python → dependências → LiveFrame.app (com autoteste) → LiveFrame.dmg. Na primeira vez leva uns 5–10 min, porque baixa um Python próprio para uma pasta de cache (`~/Library/Caches/LiveFrame-build`; não instala nada no sistema). Nas próximas, 2–5 min.
4. No fim o **LiveFrame.dmg** fica na **Mesa** e abre sozinho: arrastar **LiveFrame** para **Aplicativos** (se perguntar, **Substituir**).
5. Primeira abertura do app: como foi montado neste Mac, abre direto, sem o aviso de "desenvolvedor não identificado". (Se o .dmg for levado para **outro** Mac, lá vale: botão direito no LiveFrame → **Abrir** → **Abrir**, ou Ajustes do Sistema → Privacidade e Segurança → **Abrir Mesmo Assim**.)
6. Na primeira abertura o LiveFrame pergunta onde guardar os dados (**Sim** = `~/Library/Application Support/LiveFrame`; **Não** = escolher outra pasta). Para continuar com os eventos da versão de terminal, escolher `~/LiveFrame`. A escolha fica em `~/Library/Application Support/LiveFrame/location.json`.
7. O macOS pode perguntar se o LiveFrame pode **aceitar conexões de entrada** (FTP da câmera) e **acessar a rede local**: permitir.

Se algo falhar, a janela mostra em qual passo parou e o registro completo fica em `~/Library/Caches/LiveFrame-build/build.log`.

O app abre a tela do LiveFrame no navegador e mostra uma janelinha com a **versão**, a pasta de dados e os botões *Open LiveFrame*, *Data folder* e *Log*. Fechar a janela deixa o LiveFrame rodando (clique no ícone do Dock para trazê-la de volta); **⌘Q** encerra (pede confirmação se houver evento ao vivo). A versão também aparece no topo da tela, ao lado de "LiveFrame ECS".

- Tudo vem dentro do .app: Python, Pillow, pyftpdlib e um **ffmpeg próprio** para o recap (não precisa de Homebrew).
- Dados ficam **fora** do .app (settings, events, work, assets, inbox, logs): atualizar = arrastar o .app novo por cima.
- O .app sai para o processador do Mac em que foi montado (Apple Silicon num M1/M2/M3…).

### Gerar uma versão nova
- Subir o número em `liveframe/__init__.py` (`__version__`), atualizar a pasta no Mac e dar duplo clique de novo em `Montar LiveFrame.command`.
- GitHub Actions: pull requests e o `main` só rodam os testes no Linux (grátis). O workflow **Mac app** (runner macOS, pago em repositório privado) **nunca roda sozinho**; fica pronto para o dia em que houver minutos de macOS: Actions → Mac app → *Run workflow* (rodado numa tag `vX.Y.Z`, publica o .dmg no Release). Assinatura/notarização já preparadas por secrets (ver o topo de `.github/workflows/mac-app.yml`).
- Build manual pelo terminal (equivalente ao duplo clique): `pip install -r requirements.txt -r packaging/requirements-build.txt && python packaging/make_art.py build/art && pyinstaller --noconfirm packaging/LiveFrame.spec && dist/LiveFrame.app/Contents/MacOS/LiveFrame --selftest`.

---

## V2 · app no Mac pelo terminal

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m liveframe app        # abre http://127.0.0.1:8711
```

1. **Uma vez:** colocar LUTs (.cube), PNGs de assinatura e trilhas licenciadas em `~/LiveFrame/assets`. Em Settings → *Show camera FTP settings*, copiar servidor/porta/usuário/senha para a A7 IV (FTP Transfer, modo passivo, envio automático). A senha é gerada pelo app e fica no Keychain.
2. **No Hub:** criar a galeria do cliente (Galleries), publicar, e em *LiveFrame* clicar *Create LiveFrame key* (mostrada uma vez).
3. **No app:** *New event* → nome, cliente, LUT, assinatura, tamanho, WhatsApp do cliente e a chave da galeria (vai para o Keychain, nunca para arquivo). Eventos anteriores servem de preset.
4. **▶ Play:** a câmera loga no FTP → "Camera connected". Cada foto chega tratada em *To review*. Aprovar/descartar com clique ou teclado (`A` / `R`, `←` `→`). Aprovadas vão para a galeria do Hub; sem internet ficam na fila e saem quando ela volta (sem duplicar: o Hub ignora nome repetido).
5. **Send gallery link** no início, **Notify client** (+N, link wa.me preenchido; o Levi toca em enviar; o botão acende quando passa 1 h com fotos novas), **Build recap** com a trilha escolhida, **Close event** no fim (a fila ainda esvazia).

- Um evento ao vivo por vez. Pausado: as fotos esperam em `~/LiveFrame/inbox`.
- Cabo (fallback): Settings → *Tether folder* (pasta onde o Imaging Edge salva).
- Drive (fallback da V1): no evento, Gallery = *Drive folder*.
- A tela só responde em 127.0.0.1; o FTP escuta na rede do travel router (porta 2121, passivas 60000–60099).

---

# LiveFrame ECS · V1 (motor / linha de comando)

Sistema por trás da Booth Session: **câmera → tratamento automático (LUT + assinatura do evento) → galeria ao vivo (Google Drive) → aviso de hora em hora (SMS desde a V2.1) → reel de recap**.

> Nada vai a cliente real antes do Levi aprovar o piloto. Sem senhas ou tokens no repo: o acesso ao Drive fica no Google Drive for desktop ou no `rclone config` do Mac.

## Fluxo

```
câmera ──FTP (Wi-Fi, travel router 5 GHz)──▶ <evento>/incoming/
   JPEG  → LUT + tamanho + assinatura → review/ ──Levi aprova──▶ approved/ → ready/ → publica no Drive → sent/
                                          └──Levi descarta──▶ rejected/ (nunca publica)
   vídeo → video/ (bruto, para o recap)
   RAW   → skipped/ (o RAW fica no cartão como backup)
   original JPEG → originals/   ·   arquivo corrompido → failed/
```

- **Idempotente / sobrevive a restart:** cada arquivo é identificado pelo SHA-1 do conteúdo num ledger SQLite (`state.sqlite`). Reenvio da câmera ou restart no meio não duplica nada na galeria.
- **Fila offline:** se a internet cai, o arquivo fica em `ready/` e é reenviado com backoff (5 s → 5 min).
- **Arquivo chegando:** só é processado depois de ficar parado `--settle` segundos (padrão 2 s), para não pegar JPEG pela metade do FTP.
- **Nomes:** `<evento>_<nome da câmera>.jpg`; se dois cartões repetirem o número, ganha um sufixo.

## Instalar (Mac)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
brew install ffmpeg          # recap reel
brew install rclone          # só se usar o backend rclone
```

Servidor FTP no Mac (fora deste repo): qualquer servidor FTP local apontando para `<evento>/incoming/` (ex.: o pacote `pyftpdlib`, ou um app de FTP). Usuário/senha do FTP ficam na câmera e no servidor, nunca aqui.

## Usar num evento

```bash
cp events/example.toml events/minha-feira.toml      # editar nome, LUT, PNG, pasta do Drive, link, WhatsApp
.venv/bin/python -m liveframe run    events/minha-feira.toml   # play (Ctrl+C = pausa; rodar de novo = continua)
.venv/bin/python -m liveframe status events/minha-feira.toml
```

### Galeria (V1 = pasta compartilhada do Google Drive)
- `backend = "folder"`: copia para a pasta sincronizada pelo **Google Drive for desktop** (ex.: `~/Library/CloudStorage/GoogleDrive-…/My Drive/LiveFrame/<evento>`). Mais simples; o Drive cuida do upload e tem fila offline própria.
- `backend = "rclone"`: `rclone copyto` para um remoto configurado uma vez (`rclone config`). Útil se não quiser o Drive for desktop.

### Curadoria (verificação antes do envio)
Padrão: `curation = "review"` (decisão do Levi, 19/11/2026). Toda foto chega já tratada em `<evento>/review/` e **nada vai para a galeria sem o ok do Levi**:

- **Aprovar:** arrastar no Finder de `review/` para `approved/`. O loop publica em segundos (→ `ready/` → Drive → `sent/`).
- **Descartar:** arrastar para `rejected/`. Nunca é publicada. Se mudar de ideia, arrastar de `rejected/` para `approved/`.
- **Pelo terminal:** `.venv/bin/python -m liveframe approve events/minha-feira.toml` aprova tudo que está em `review/`; com nomes de arquivo, só esses.
- `status` mostra quantas estão esperando em `review`.
- Dica: deixar a pasta `review/` aberta no Finder em modo galeria (ou no Preview) ao lado da câmera.

Outros modos: `"all"` (publica tudo direto) e `"flagged"` (só fotos com nota na câmera ≥ `min_rating`, lida do EXIF Rating ou do XMP; validar no piloto se a câmera grava a nota no JPEG enviado).

### Aviso de hora em hora
```bash
.venv/bin/python -m liveframe notify events/minha-feira.toml --open
```
Conta as fotos que foram para `sent/` (ou seja, já aprovadas e publicadas) desde o último aviso. Se N = 0, não faz nada. Se N > 0, monta a mensagem em inglês (*"📸 +N new photos from {event} are live in your gallery: {link}"*), mostra notificação no Mac e, com `--open`, abre o WhatsApp com o texto já preenchido para o Levi tocar em enviar. **Nada é enviado sozinho** (API oficial é V3; envio manual por wa.me confirmado pelo Levi para a V1). Agendar com `launchd/com.ecs.liveframe.notify.plist` (instruções no arquivo). Log em `<evento>/notices.log`.

### Recap reel (30–60 s, 9:16)
```bash
.venv/bin/python -m liveframe recap events/minha-feira.toml --music trilha.m4a --bpm 118 --duration 45
```
Pega os clipes de `video/`, corta no ritmo (padrão 4 batidas por corte), aplica o **mesmo .cube** das fotos, enquadra 1080×1920, põe a assinatura (`signature_portrait`, senão `signature`) e a trilha com fade. Sai `recap/<evento>_recap.mp4` + `.json` com qual trecho de qual clipe entrou. `--music-start` escolhe o ponto da música; `--dry-run` mostra o plano sem renderizar. O Levi aprova antes de qualquer envio.

## Testar sem câmera

```bash
.venv/bin/python -m liveframe samples samples/        # LUT, PNG de moldura/logo e trilha de exemplo
.venv/bin/python -m unittest discover -s tests -v     # 33 testes: V1 + app V2 (eventos, FTP, revisão, galeria do Hub, fila offline)
```

## Pendências para o piloto
- LUT (.cube) aprovado e PNG de assinatura reais (hoje: amostras geradas por código).
- Trilha licenciada escolhida pelo Levi.
- Câmera com FTP automático (A7 IV / A7C II); a A7 III só manda em lote.

V2: painel local (criar evento, play/pause, status) e galeria com marca no Hub. V3: WhatsApp Business API oficial, segundo operador.
