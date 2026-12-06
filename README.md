# cortai — cortes automáticos de live

O cortai acompanha várias lives, mantém um buffer em disco e combina sinais de áudio e chat para escolher trechos candidatos. Ele transcreve esses trechos, usa um modelo para avaliar o contexto e gera clipes verticais com legenda e marca. A publicação no YouTube é opcional.

## Instalação

### Direto na máquina

Clone este repositório e abra a pasta `cortai` no terminal. Use Python 3.10 ou mais recente e instale FFmpeg e FFprobe. A compilação do FFmpeg precisa incluir libass para renderizar as legendas e os textos. [Downloads do FFmpeg](https://ffmpeg.org/download.html)

No PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
Copy-Item .env.example .env
python -m pip install -r requirements.txt
```

No Linux ou macOS:

```bash
python3 -m venv .venv
source .venv/bin/activate
cp .env.example .env
python -m pip install -r requirements.txt
```

Preencha `OPENROUTER_API_KEY` no `.env`. A configuração fornecida usa essa chave para o juiz Jev, os modelos de título e gancho e a primeira opção de transcrição. `GROQ_API_KEY` e `OPENAI_API_KEY` habilitam as alternativas de transcrição na cadeia padrão. O backend `local` exige que `faster-whisper` esteja instalado separadamente.

Com o ambiente virtual ativo, confira a instalação:

```powershell
python cortai.py doctor
```

`doctor` verifica as ferramentas de vídeo, a disponibilidade da cadeia de transcrição, as chaves configuradas e o espaço em disco. Pode baixar o modelo local YuNet se ele ainda não estiver em `models/`. Corrija as entradas `[FAIL]` antes de seguir. Se o terminal não encontrar o Python ou o FFmpeg, confira o PATH e reabra o terminal.

### Docker

Copie `.env.example` para `.env` e preencha `OPENROUTER_API_KEY` e `PANEL_PASSWORD`. O painel do Compose exige senha de pelo menos oito caracteres na primeira inicialização.

```bash
docker compose up --build -d
docker compose logs -f cortes
```

O Compose inicia `cortes` para captura e processamento e `painel` para servir a interface na porta 8787. Os dois serviços compartilham `work/`, `out/`, `config.json` e `branding/` com a máquina. Use HTTPS por meio de um proxy ao expor o painel na internet.

## Uso

Troque as URLs de exemplo pelas lives que você quer acompanhar:

```powershell
python cortai.py add --url https://www.twitch.tv/canal1
python cortai.py add --url 'https://www.youtube.com/watch?v=EXEMPLO1234'
python cortai.py list
```

Rode o supervisor em um terminal:

```powershell
python cortai.py run
```

Para acompanhar apenas a live `canal1`, inicie o supervisor com este comando:

```powershell
python cortai.py run --only canal1
```

Em outro terminal, abra o painel em `http://127.0.0.1:8787` ou liste os clipes no terminal:

```powershell
python cortai.py serve --no-browser
python cortai.py clips
```

O painel roda em primeiro plano. Execute `clips` em outro terminal ou depois de encerrar o painel. Sem `--no-browser`, `serve` abre o navegador.

### Painel

O painel mostra o estado da captura, o buffer, uma prévia recente da live, os candidatos e as justificativas, além dos clipes com player. Os votos nos clipes ficam no SQLite e o painel mostra a proporção de votos positivos entre os clipes avaliados.

Você também pode cadastrar uma live pelo painel com o supervisor em execução. Ele detecta o novo cadastro no próximo ciclo. Para parar uma live pelo terminal:

```powershell
python cortai.py rm canal1
```

O comando mantém o cadastro e os clipes. O botão **remover** do painel pede confirmação e também apaga os registros, a mídia local e o buffer associados à live. Vídeos que já foram enviados ao YouTube continuam lá.

A saída fica em `out/AAAA-MM-DD/<slug>/<slug>_HHMMSS_<score>.mp4`, com a nota multiplicada por 10 no nome. O arquivo `.txt` contém o título, a descrição e as hashtags. O `.json` reúne metadados como `title`, `hook`, `caption`, `hashtags`, `start_ts`, `end_ts`, `score` e a transcrição em `text`. Um postador externo pode acompanhar esses arquivos em `out/`.

### Autenticação do painel

Em loopback, o painel funciona sem senha enquanto nenhuma senha estiver configurada. Para expor na rede local, configure `PANEL_PASSWORD` antes da primeira inicialização ou defina a senha com `passwd`:

```powershell
python cortai.py passwd
python cortai.py serve --host 0.0.0.0 --no-browser
```

Atrás de um proxy HTTPS, inicie o painel com o cookie seguro:

```powershell
python cortai.py serve --host 0.0.0.0 --secure-cookie --no-browser
```

A sessão usa um cookie `HttpOnly` e `SameSite=Strict` com validade de 12 horas. Cinco tentativas incorretas bloqueiam o IP por cinco minutos.

## Configuração

| Arquivo | Conteúdo |
|---|---|
| `.env` | Chaves de API, senha inicial do painel e overrides |
| `config.json` | Captura, seleção de momentos, vídeo, marca, publicação e templates |
| `work/cortai.db` | Lives, clipes, votos, custos, logs e fila |
| `work/panel_auth.json` | Hash da senha e segredo da sessão |
| `work/youtube_token.json` | Credencial OAuth do YouTube |
| `work/<slug>/facecam.json` | Detecção de facecam em cache |

Passe `--config caminho.json` **antes** do subcomando para carregar outro arquivo. Caminhos relativos de `work_dir` e `out_dir` são resolvidos a partir da raiz do projeto. A credencial do YouTube usa sempre a pasta `work/` da raiz.

No `.env`, prefixe a chave com `CORTAI_` e separe os níveis com dois underscores. Por exemplo:

```dotenv
CORTAI_RENDER__MODE=crop
CORTAI_RENDER__KARAOKE_SIZE=110
CORTAI_MOMENTS__PEAK_Z=1.7
CORTAI_PUBLISH__AUTO=true
CORTAI_PUBLISH__AUTO_MIN_SCORE=8
CORTAI_ASR__KEYTERMS=GTA,Trevor,Franklin
```

Overrides são convertidos conforme o tipo do valor que substituem. Use listas separadas por vírgulas e booleanos como `true` ou `false`. Uma variável já exportada tem prioridade sobre o `.env`. Ambas têm prioridade sobre o JSON, inclusive sobre as mudanças salvas pelo painel.

### Cortes, layout e transcrição

| Ajuste | Efeito |
|---|---|
| `live.window_s` | Duração da janela de análise |
| `moments.peak_z` e `moments.min_sep_s` | Limiar para selecionar picos e distância mínima entre eles |
| `classify.min_score` | Nota mínima para gerar um clipe |
| `moments.context_pre_s` e `moments.context_post_s` | Contexto antes e depois do pico |
| `moments.pre_roll_s` e `moments.post_roll_s` | Limites em torno do pico quando faltam os limites previstos pelo classificador |
| `moments.min_clip_s` e `moments.max_clip_s` | Duração mínima e máxima desejada, limitada pela mídia disponível |
| `render.mode` | `pad_blur` preenche as bordas com fundo desfocado. `crop` corta para vertical e tenta calcular um centro horizontal por clipe com base no movimento |
| `render.karaoke_size`, `render.karaoke_words` e `render.karaoke_accent` | Tamanho, palavras por grupo e cor ASS da palavra destacada. Sem tempos por palavra a legenda usa frases |
| `asr.keyterms` | Termos enviados ao Scribe para orientar o reconhecimento. Se forem rejeitados, o cliente tenta novamente sem eles |
| `classify.frames` e `classify.copy_frames` | Frames do juiz e frames enviados para a geração de título e gancho na cascata |

Os padrões fornecidos em `config.json` usam `elevenlabs/scribe-v2` para transcrição, `typesafe/jev-1.14` como juiz e `z-ai/glm-5.3-flash` seguido de `anthropic/claude-haiku-5.5` para a geração de texto. O custo exibido usa o custo informado pelo provedor quando disponível e as estimativas de `pricing` nos caminhos que não recebem esse valor.

Exemplo para restringir a transcrição a um provedor:

```json
{
  "asr": { "chain": ["openrouter"] }
}
```

Exemplo de substituição da lista de provedores de texto:

```json
{
  "llm": {
    "providers": [
      {
        "name": "gemini",
        "kind": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "google/gemini-2.5-flash",
        "key_env": "OPENROUTER_API_KEY"
      }
    ]
  }
}
```

`kind: "openai"` usa um endpoint compatível com a API OpenAI. `kind: "anthropic"` usa a API nativa da Anthropic. Reinicie o supervisor para trocar os clientes de transcrição ou de texto. Ajustes de corte, vídeo, marca e publicação são recarregados durante a execução.

### Facecam e marca

`facecam.provider` aceita `jev` e `yunet`. O Jev usa o OpenRouter para localizar a caixa da câmera. Sem essa chave, o cache recorre ao YuNet, que usa rostos nos cantos como referência. Ajuste `facecam.pad` (3,4 na configuração fornecida) e `facecam.min_frame_hits` para o detector local. `facecam.refresh_s` controla o intervalo de reavaliação.

O layout de um clipe pode ser `pip` (jogo com câmera destacada), `face` (foco na câmera) ou `game` (jogo). Os clipes que vão usar a câmera passam por uma confirmação no trecho. Se ela mudou de lugar, o worker tenta encontrá-la novamente. Se não houver detecção, usa `game`. Ajuste `render.pip_scale`, `render.pip_position` (`tr`, `tl`, `br`, `bl`) e `render.pip_offset_y` para posicionar a câmera.

O comando de diagnóstico de facecam usa YuNet tanto para testar o buffer quanto um arquivo local:

```powershell
python cortai.py facecam canal1
python cortai.py facecam --file gravacao.mp4
```

Veja os ajustes de logo e rodapé no [guia de marca](branding/README.md).

## Publicar no YouTube

1. Crie um projeto no Google Cloud e habilite a **YouTube Data API v3**.
2. Configure a tela de consentimento OAuth. Se o app estiver em teste, inclua a conta que publica nos usuários de teste.
3. Crie um cliente OAuth do tipo **App para computador**. Baixe o JSON como `client_secret.json` e coloque na raiz do projeto ou em `work/`. [Guia de OAuth para apps instalados](https://developers.google.com/identity/protocols/oauth2/native-app)

Autorize em uma máquina com navegador:

```powershell
python cortai.py youtube auth
python cortai.py youtube status
```

A autorização salva o token em `work/youtube_token.json`. Para usar em outra máquina ou no Docker, transfira o token de forma privada para `work/` da instalação de destino. O token contém os dados necessários para renovar o acesso. Use `youtube status` para conferir se o arquivo foi encontrado e repita a autorização se o acesso for revogado.

Para publicar manualmente, substitua `15` pelo ID exibido por `clips`:

```powershell
python cortai.py publish --clip 15 --privacy unlisted
```

O botão **publicar no YouTube** do painel enfileira o envio em segundo plano. Com a publicação automática ativada, o supervisor enfileira novos clipes cuja nota atinge `auto_min_score`. Os exemplos JSON devem ser mesclados às seções correspondentes de `config.json`.

```json
{
  "publish": {
    "auto": true,
    "auto_min_score": 7.5,
    "privacy": "unlisted",
    "category_id": "20"
  }
}
```

### Fila, novas tentativas e horários

```json
{
  "publish": {
    "schedule_hours": [19, 20],
    "min_gap_minutes": 90,
    "max_attempts": 5,
    "retry_minutes": 5,
    "max_per_day": 6
  }
}
```

- Com `schedule_hours` vazio, a fila pode enviar em qualquer horário. Com horários definidos, a publicação automática usa o próximo horário local elegível e envia o vídeo como privado com `publishAt`. O intervalo mínimo espaça os horários agendados ou os envios automáticos sem agendamento. O exemplo usa o intervalo de 90 minutos do `config.json` fornecido.
- A publicação manual de um clipe novo ignora a janela e o intervalo mínimo. Depois que o primeiro worker inicia, o supervisor verifica a fila a cada 30 segundos.
- Com cinco tentativas, as quatro esperas após falhas são de 5, 10, 20 e 40 minutos. Se a última tentativa falhar, o painel mostra o erro e permite reenviar.
- A cota de API do projeto e o limite de uploads do canal são distintos. Para ambos, o cortai pausa até a próxima meia-noite no horário do Pacífico e preserva as tentativas. Consulte a documentação do YouTube para a cota do projeto. [Cotas da YouTube Data API](https://developers.google.com/youtube/data/determine_quota_cost)
- `max_per_day` conta envios concluídos desde a meia-noite local, inclusive os agendados. O valor `0` desativa esse limite próprio.

```powershell
python cortai.py queue
python cortai.py queue --drain
```

`queue --drain` tenta os jobs vencidos e antecipa os que esperam apenas o intervalo. A pausa por cota e as esperas depois de falhas continuam valendo. O comando retorna código diferente de zero se uma tentativa processada falhar.

## Limpeza automática

```json
{
  "maintenance": {
    "enabled": true,
    "clip_retention_days": 30,
    "keep_unpublished_days": 0,
    "db_retention_days": 90,
    "run_every_hours": 6
  }
}
```

A limpeza roda no início do processamento do supervisor e depois no intervalo de `run_every_hours`. Remove arquivos de clipes publicados mais antigos que `clip_retention_days`, arquivos órfãos antigos em `out/` e linhas antigas de log e custo conforme `db_retention_days`. `keep_unpublished_days: 0` mantém a mídia dos clipes cadastrados que ainda não foram publicados. O histórico de clipes permanece no banco com status `purged` após a remoção da mídia.

```powershell
python cortai.py purge --dry-run
python cortai.py purge
```

O painel também oferece **simular** e **limpar agora** em configurações. Use a simulação para conferir o que sairia antes de aplicar a limpeza.

## Testes e contribuição

Veja como preparar o ambiente de desenvolvimento e executar as verificações da CI em [CONTRIBUTING.md](CONTRIBUTING.md). Para exercitar o FFmpeg da sua instalação com vídeo sintético, rode:

```powershell
python cortai.py selftest
```

O teste de ponta a ponta usa FFmpeg com libass e FFprobe e recria `work/_selftest/` a cada execução. Ele usa transcrição sintética e dispensa chaves de API e acesso à rede.

Veja o [mapa dos módulos e do fluxo de dados](docs/ARCHITECTURE.md).

## Licença e conteúdo

O código é licenciado sob a [MIT](LICENSE). Use apenas lives cujos responsáveis autorizaram os cortes e verifique as regras da plataforma onde você pretende publicá-los.
