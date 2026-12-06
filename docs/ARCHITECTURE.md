# Arquitetura do cortai

O cortai acompanha lives, usa áudio e chat para encontrar momentos candidatos e renderiza os aprovados como clipes verticais. O painel permite acompanhar a captura, ajustar a configuração e gerenciar clipes e publicações no YouTube.

## Entrada e execução

- `python cortai.py add --url URL` cadastra uma live. `python cortai.py run` inicia o supervisor e `python cortai.py serve` inicia o painel HTTP, por padrão em `127.0.0.1:8787`.
- `pipeline/config.py` combina os padrões, `config.json` e os overrides `CORTAI_*`. A CLI também carrega `.env` para variáveis como as chaves dos provedores. O painel atualiza `config.json`.
- A aplicação roda a partir dos arquivos Python. Instale as dependências de `requirements.txt` com Python 3.10 ou mais recente. A captura e o render usam FFmpeg, FFprobe e libass. A CI compila os módulos para bytecode e executa os testes offline no Linux e no Windows. [Instruções de instalação](../README.md#instalação)

## Fluxo do clipe

1. `cortai/supervisor.py` acompanha as lives ativas no SQLite, inicia um `StreamWorker` por live e processa a fila de publicação e a limpeza periódica.
2. `cortai/capture.py` resolve a URL via Streamlink ou yt-dlp. O FFmpeg grava segmentos MPEG-TS em `work/<slug>/ring/`, e `cortai/ring.py` mantém e materializa as janelas recentes. `cortai/twitch_irc.py` e `cortai/chatlive.py` fornecem o sinal de chat.
3. `cortai/worker.py` coordena cada janela. `pipeline/audio.py` extrai sinais por segundo e `pipeline/moments.py` combina áudio e chat para escolher picos. `cortai/asr.py` normaliza a transcrição, `cortai/classify.py` decide se vale cortar e define os limites, e `cortai/llm.py` alterna entre provedores configurados.
4. `pipeline/render.py` monta o vídeo vertical e a legenda ASS. `cortai/templates.py` combina os ajustes de vídeo e marca de cada live, e `cortai/facecam.py` detecta e confirma a facecam quando aplicável. O worker grava vídeo, miniatura e metadados em `out/` e registra o clipe no banco.

## Estado e integrações

- `cortai/db.py` mantém lives, clipes, votos, custos, logs e a fila em `work/cortai.db` (SQLite em modo WAL).
- `cortai/server.py` expõe as páginas e rotas do painel. `cortai/dashboard.py` agrega o estado e `cortai/auth.py` gerencia a senha e as sessões.
- `cortai/publish.py` controla agendamento, intervalos e novas tentativas. `cortai/publish_youtube.py` implementa OAuth e upload. `cortai/maintenance.py` aplica a retenção de arquivos e registros.
