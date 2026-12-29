# HC Overview — instruções do projeto

Responder sempre em português (pt-BR).

## Regra nº 1: o login do Maestro/Assumptions nunca pode dar timeout

O Maestro e o Assumptions fazem login chamando `/api/central/identificar-por-chave` e `/api/central/autorizar` e esperam **só 3 s**. Quando passa disso, aparece "A HC Overview não respondeu dentro do prazo". Isso já aconteceu várias vezes e não pode acontecer de novo. Toda mudança precisa respeitar:

1. **Nada pesado no caminho de uma requisição.** Auditoria FCLM, attendance, casamento de nomes e recálculos ficam fora dos hooks chamados por toda tela (`_reset_chamada_por_virada_de_turno`, `_pendencias_count`). Trabalho periódico vai para o timer em segundo plano (`iniciar_timer_attendance`), com advisory lock e pausas.
2. **Rotas de `/api/central/*` ficam leves**: poucas consultas por índice, sem import de planilha, sem cálculo e sem chamada externa.
3. **Migrações do boot passam por `with _migracao(engine) as conn:`** (models/migracao.py). Esse helper pula o DDL que já está aplicado e desiste em 3 s, para não travar a fila de leituras do container antigo durante o deploy.
4. **O servidor roda com vários processos** (gunicorn.conf.py: `HC_WORKERS`, padrão 3, gthread, preload). Não voltar para 1 worker. Estado guardado em memória não é compartilhado entre processos, então o que precisa valer para todos fica no banco.
5. **Poucos pushes.** Cada push na `main` é um deploy no Railway e reinicia o servidor. Junte as mudanças num commit só, em vez de vários seguidos.
6. **Diagnóstico:** toda chamada central acima de 1,5 s aparece no log do Railway como `[CENTRAL LENTO]`.

## Outras regras

- Sempre fazer commit + push na `main` ao terminar, sem perguntar. Nunca commitar `.pyc`.
- Migrações de banco ficam no `app.py`, com print de verificação para o Railway.
