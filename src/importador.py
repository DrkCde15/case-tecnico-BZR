"""Persistência idempotente de precatórios e pagamentos no PostgreSQL."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
from src.limpeza import serializar_json
from src.loader import load_json
from src.norm import converter_data, converter_valor, normalizar_nome, normalizar_processo
from src.prazo import calcular_prazo
from src.validacao import classificar_eventos


def calcular_hash_arquivo(caminho: Path) -> str:
    """Calcula o hash SHA-256 em hexadecimal do arquivo informado."""
    return hashlib.sha256(Path(caminho).read_bytes()).hexdigest()


def _data_apresentacao_do_registro(registro: dict):
    """Extrai e normaliza a data de apresentação de um registro, se houver."""
    for campo in ("apresentado_em", "data_apresentacao", "data_apresentação"):
        if campo in registro and registro[campo]:
            return converter_data(registro[campo])
    return None


def importar_precatorios(conn, registros: list[dict], apresentacoes: dict | None = None) -> dict:
    """Insere ou atualiza precatórios no banco usando ``numero_processo`` único."""
    apresentacoes = apresentacoes or {}
    inseridos_ou_atualizados = 0
    ignorados = 0

    sql = """
        INSERT INTO precatorio (
            numero_processo, ente_devedor, valor_face, apresentado_em, prazo_pagamento
        )
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (numero_processo) DO UPDATE SET
            ente_devedor = EXCLUDED.ente_devedor,
            valor_face = EXCLUDED.valor_face,
            apresentado_em = COALESCE(EXCLUDED.apresentado_em, precatorio.apresentado_em),
            prazo_pagamento = COALESCE(EXCLUDED.prazo_pagamento, precatorio.prazo_pagamento)
    """

    try:
        with conn.cursor() as cur:
            for registro in registros:
                processo = normalizar_processo(
                    registro.get("numero_processo") or registro.get("processo")
                )
                ente = normalizar_nome(
                    registro.get("ente_devedor") or registro.get("ente") or ""
                )
                valor = converter_valor(
                    registro.get("valor_face")
                    if "valor_face" in registro
                    else registro.get("valor")
                )

                if processo is None or not ente or valor is None or valor < 0:
                    ignorados += 1
                    continue

                apresentado_em = _data_apresentacao_do_registro(registro)
                if apresentado_em is None:
                    apresentado_em = apresentacoes.get(processo)

                prazo = calcular_prazo(apresentado_em) if apresentado_em else None
                cur.execute(sql, (processo, ente, valor, apresentado_em, prazo))
                inseridos_ou_atualizados += 1

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "importados": inseridos_ou_atualizados,
        "ignorados": ignorados,
    }


def _inserir_staging(cur, importacao_id: int, evento_id: str | None, registro, status: str, motivo: str | None, precatorio_id: int | None = None):
    """Registra uma linha bruta em ``pagamento_staging`` com payload JSON."""
    item = registro if isinstance(registro, dict) else {}
    payload = json.dumps(registro, ensure_ascii=False, default=serializar_json)

    cur.execute(
        """
        INSERT INTO pagamento_staging (
            importacao_id, evento_id, processo, valor, data_pagamento,
            tipo, atualizado_em, precatorio_id, payload, status, motivo
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            importacao_id,
            evento_id,
            None if item.get("processo") is None else str(item.get("processo")),
            None if item.get("valor") is None else str(item.get("valor")),
            None if item.get("data_pagamento") is None else str(item.get("data_pagamento")),
            None if item.get("tipo") is None else str(item.get("tipo")),
            None if item.get("atualizado_em") is None else str(item.get("atualizado_em")),
            precatorio_id,
            payload,
            status,
            motivo,
        ),
    )


def importar_pagamentos(conn, caminho_arquivo: Path) -> dict:
    """Executa a importação idempotente de ``pagamentos.json`` via staging.

    Fluxo em transação única:
    1. Registra o arquivo em ``importacao`` pelo ``hash_arquivo``; se já existir,
       interrompe sem alterar pagamentos.
    2. Classifica eventos com ``classificar_eventos``.
    3. Grava pendentes e duplicatas descartadas em ``pagamento_staging`` como
       ``rejeitado`` com o motivo.
    4. Para cada evento importável, localiza ``precatorio_id`` e faz upsert em
       ``pagamento`` apenas quando ``atualizado_em`` for mais recente.
    5. Atualiza os totais e o status da ``importacao``.
    """
    caminho = Path(caminho_arquivo)
    hash_arquivo = calcular_hash_arquivo(caminho)
    registros = load_json(caminho)

    if not isinstance(registros, list):
        raise ValueError("O arquivo de pagamentos deve conter uma lista JSON.")

    classificacao = classificar_eventos(registros)
    total_importados = 0
    total_rejeitados = 0

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO importacao (arquivo, hash_arquivo, total_registros)
                VALUES (%s, %s, %s)
                ON CONFLICT (hash_arquivo) DO NOTHING
                RETURNING id
                """,
                (caminho.name, hash_arquivo, len(registros)),
            )
            linha = cur.fetchone()

            if linha is None:
                conn.rollback()
                return {
                    "status": "ja_importado",
                    "arquivo": caminho.name,
                    "hash_arquivo": hash_arquivo,
                    "total_registros": len(registros),
                    "total_importados": 0,
                    "total_rejeitados": 0,
                }

            importacao_id = linha[0]
            eventos_no_staging = set()

            def _evento_id_staging(evento_id):
                if evento_id and evento_id not in eventos_no_staging:
                    eventos_no_staging.add(evento_id)
                    return evento_id
                return None

            for item in classificacao["pendentes"]:
                _inserir_staging(
                    cur,
                    importacao_id,
                    _evento_id_staging(item.get("evento_id")),
                    item.get("registro"),
                    "rejeitado",
                    "; ".join(item.get("motivos", [])),
                )
                total_rejeitados += 1

            for item in classificacao["descartados"]:
                _inserir_staging(
                    cur,
                    importacao_id,
                    _evento_id_staging(item.get("evento_id")),
                    item.get("registro"),
                    "rejeitado",
                    item.get("motivo"),
                )
                total_rejeitados += 1

            for evento in classificacao["importaveis"]:
                cur.execute(
                    "SELECT id FROM precatorio WHERE numero_processo = %s",
                    (evento["processo"],),
                )
                proc = cur.fetchone()

                if proc is None:
                    _inserir_staging(
                        cur,
                        importacao_id,
                        _evento_id_staging(evento["evento_id"]),
                        evento,
                        "rejeitado",
                        "Precatório não encontrado para o processo.",
                    )
                    total_rejeitados += 1
                    continue

                precatorio_id = proc[0]
                atualizado_em = datetime.fromisoformat(
                    evento["atualizado_em"].replace("Z", "+00:00")
                )

                cur.execute(
                    """
                    INSERT INTO pagamento (
                        precatorio_id, evento_id, tipo, valor, pago_em,
                        atualizado_em, importacao_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (evento_id) DO UPDATE SET
                        precatorio_id = EXCLUDED.precatorio_id,
                        tipo = EXCLUDED.tipo,
                        valor = EXCLUDED.valor,
                        pago_em = EXCLUDED.pago_em,
                        atualizado_em = EXCLUDED.atualizado_em,
                        importacao_id = EXCLUDED.importacao_id
                    WHERE pagamento.atualizado_em IS NULL
                       OR EXCLUDED.atualizado_em > pagamento.atualizado_em
                    """,
                    (
                        precatorio_id,
                        evento["evento_id"],
                        evento["tipo"],
                        evento["valor"],
                        evento["data_pagamento"],
                        atualizado_em,
                        importacao_id,
                    ),
                )
                _inserir_staging(
                    cur,
                    importacao_id,
                    _evento_id_staging(evento["evento_id"]),
                    evento,
                    "importado",
                    None,
                    precatorio_id=precatorio_id,
                )
                total_importados += 1

            cur.execute(
                """
                UPDATE importacao
                SET status = 'processado',
                    processado_em = now(),
                    total_importados = %s,
                    total_rejeitados = %s
                WHERE id = %s
                """,
                (total_importados, total_rejeitados, importacao_id),
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "status": "processado",
        "importacao_id": importacao_id,
        "arquivo": caminho.name,
        "hash_arquivo": hash_arquivo,
        "total_registros": len(registros),
        "total_importados": total_importados,
        "total_rejeitados": total_rejeitados,
    }
