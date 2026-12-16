# Ideias pendentes

Anotado para depois. Nada aqui está implementado.

## 1. Loop de analytics (a mais importante)

**Problema:** o sistema decide por heurística e nunca descobre se acertou. A nota do
clipe é uma opinião do modelo, não uma medida de resultado.

**Ideia:** depois de publicar, ler as estatísticas do vídeo e gravar no banco.

- Dados propostos por clipe: visualizações, curtidas, comentários, data da última
  coleta e visualizações nas primeiras 24 horas. A fonte seria o recurso de
  estatísticas dos vídeos da YouTube Data API.
- Retenção e CTR de impressão exigem a **YouTube Analytics API** (outro escopo OAuth:
  `yt-analytics.readonly`). Vale depois do primeiro passo.
- Coleta: job diário nos primeiros 7 dias de cada vídeo (o pico de Shorts é nas
  primeiras 48h).

**O que isso destrava:**

1. Responder "quantos dos clipes aprovados dão view?" — hoje não sabemos.
2. Correlacionar `score` do classificador com `views`. Se clipe nota 8 rende o mesmo
   que nota 5, a nota não serve e o gate precisa ser refeito.
3. Ajustar `moments.peak_z` e `classify.min_score` com dado, não com intuição.
4. Ranking de layout: `pip` vs `face` vs `game` por views. Hoje é escolha do modelo
   sem nenhum retorno.

Uma interface futura poderia oferecer coleta e relatório de nota por visualizações.

## 2. Um token por canal

Hoje `work/youtube_token.json` é uma conta só. Quem roda vários canais precisa trocar
o arquivo na mão. Correção: token por template (`work/tokens/<template>.json`) e o
upload escolhe pelo template da live.

## 3. Instalador / updater

Um atualizador poderia reunir a atualização do checkout e das dependências e avisar
quando o supervisor precisar ser reiniciado.

## 4. Variação de gancho e título

Gerar 2–3 opções de gancho por clipe e sortear (ou testar A/B com dois uploads
não listados). Só faz sentido medir depois do item 1.

## 5. Fila com prioridade

A fila já distribui publicações automáticas usando `publish.schedule_hours` e
`publish.min_gap_minutes`. A ideia pendente é dar prioridade a determinados clipes
dentro da fila.
