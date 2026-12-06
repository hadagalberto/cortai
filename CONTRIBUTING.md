# Como contribuir

## Ambiente de desenvolvimento

Use Python 3.10 ou mais recente e uma instalação do Node.js com suporte a `node --test` para os testes do painel. Crie e ative um ambiente virtual conforme a [instalação no README](README.md#direto-na-máquina).

Na raiz do repositório com o ambiente virtual ativo:

```bash
python -m pip install -r requirements-dev.txt
```

## Verificações

Execute as mesmas verificações usadas na CI:

```bash
python -m compileall -q cortai.py cortai pipeline
python -m ruff check --config pyproject.toml --no-cache cortai.py cortai pipeline tests
python -m mypy cortai pipeline
python -m mypy cortai.py
python -m pytest -q
node --test tests/panel-ui.test.cjs
```

A aplicação roda diretamente dos fontes. O passo de build da CI compila os módulos para bytecode. A suíte usa SQLite temporário, dados sintéticos e fakes para mídia, rede e serviços externos. Ela roda sem FFmpeg, navegador, Docker, arquivo `.env` ou credenciais. Os testes do painel executam o JavaScript no Node.js.

Ao testar um erro, cubra também a entrada válida mais próxima e verifique o resultado ou estado persistido. Derive os valores esperados de uma especificação, de uma implementação independente ou de um cálculo explicado no teste.

## Estrutura

| Caminho | Responsabilidade |
|---|---|
| `cortai.py` | CLI, configuração inicial e códigos de saída |
| `cortai/` | Captura, supervisor, workers, banco, painel e publicação |
| `pipeline/` | Configuração, análise de áudio, seleção de picos e renderização |
| `tests/` | Testes Python e testes JavaScript do painel |
| `.github/workflows/test.yml` | Verificações em Linux e Windows |
| `docs/` | Arquitetura, auditoria e ideias pendentes |

Veja o [fluxo de dados e os módulos](docs/ARCHITECTURE.md).
