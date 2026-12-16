# Changelog

## Unreleased

- Corrigidos os exemplos de configuração, a documentação da fila e as instruções de OAuth, instalação e uso do painel.
- O diagnóstico reconhece a transcrição via OpenRouter e verifica o filtro ASS do FFmpeg.
- O `selftest` continua offline mesmo com uma chave do OpenRouter configurada.
- A CLI informa falhas de configuração, inicialização do painel, autenticação e mídia sem exibir rastreamentos de pilha para erros esperados. A drenagem da fila sinaliza falhas de publicação no código de saída.
- Interromper `passwd` com Ctrl+C preserva a senha cadastrada. Interromper a captura do `selftest` encerra o processo de mídia. Ambos retornam código 130 sem rastreamento de pilha.
- A CLI e o painel informam quando uma live a ser parada não está cadastrada. O cadastro pela CLI usa a mesma identificação de plataforma e slug do painel.
- Adicionados o guia de contribuição, testes offline dos exemplos executáveis e cobertura para caminhos de erro e recuperação.
