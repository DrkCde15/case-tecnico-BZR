from datetime import date
from decimal import Decimal
import json
import pytest
from src import importador


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._resultado = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        sql_norm = " ".join(sql.split())
        self.db["queries"].append((sql_norm, params))
        self._resultado = None

        if self.db.get("falhar_em") and self.db["falhar_em"] in sql_norm:
            raise RuntimeError("erro simulado no banco")

        if sql_norm.startswith("INSERT INTO importacao"):
            arquivo, hash_arquivo, total_registros = params
            if hash_arquivo in self.db["importacoes_por_hash"]:
                self._resultado = None
                return
            imp_id = len(self.db["importacoes"]) + 1
            registro = {
                "id": imp_id,
                "arquivo": arquivo,
                "hash_arquivo": hash_arquivo,
                "status": "recebido",
                "total_registros": total_registros,
                "total_importados": 0,
                "total_rejeitados": 0,
            }
            self.db["importacoes"][imp_id] = registro
            self.db["importacoes_por_hash"][hash_arquivo] = imp_id
            self._resultado = (imp_id,)

        elif sql_norm.startswith("SELECT id FROM precatorio"):
            processo = params[0]
            proc_id = self.db["precatorios"].get(processo)
            self._resultado = None if proc_id is None else (proc_id,)

        elif sql_norm.startswith("INSERT INTO pagamento_staging"):
            imp_id, evento_id = params[0], params[1]
            if evento_id is not None:
                chave = (imp_id, evento_id)
                if chave in self.db["staging_chaves"]:
                    raise ValueError(f"chave duplicada no staging: {chave}")
                self.db["staging_chaves"].add(chave)
            self.db["staging"].append(params)

        elif sql_norm.startswith("INSERT INTO pagamento "):
            evento_id = params[1]
            atualizado_em = params[5]
            existente = self.db["pagamentos"].get(evento_id)
            if existente is None or atualizado_em > existente["atualizado_em"]:
                self.db["pagamentos"][evento_id] = {
                    "precatorio_id": params[0],
                    "evento_id": evento_id,
                    "tipo": params[2],
                    "valor": params[3],
                    "pago_em": params[4],
                    "atualizado_em": atualizado_em,
                    "importacao_id": params[6],
                }

        elif sql_norm.startswith("UPDATE importacao"):
            total_importados, total_rejeitados, imp_id = params
            self.db["importacoes"][imp_id].update(
                status="processado",
                total_importados=total_importados,
                total_rejeitados=total_rejeitados,
            )

    def fetchone(self):
        return self._resultado


class FakeConn:
    def __init__(self, precatorios=None, falhar_em=None):
        self.db = {
            "precatorios": dict(precatorios or {}),
            "importacoes": {},
            "importacoes_por_hash": {},
            "staging": [],
            "staging_chaves": set(),
            "pagamentos": {},
            "queries": [],
            "falhar_em": falhar_em,
        }
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self.db)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class TestImportarPrecatorios:
    def test_calcula_prazo_e_ignora_invalidos(self):
        conn = FakeConn()
        registros = [
            {
                "numero_processo": "00123451020198260053",
                "ente_devedor": "Município de São Paulo",
                "valor_face": "45.000,00",
            },
            {
                "numero_processo": "123",
                "ente_devedor": "X",
                "valor_face": "100.00",
            },
        ]
        apresentacoes = {"0012345-10.2019.8.26.0053": date(2025, 4, 2)}

        resumo = importador.importar_precatorios(conn, registros, apresentacoes)

        assert resumo == {"importados": 1, "ignorados": 1}
        assert conn.commits == 1
        _, params = conn.db["queries"][0]
        assert params == (
            "0012345-10.2019.8.26.0053",
            "MUNICIPIO DE SAO PAULO",
            Decimal("45000.00"),
            date(2025, 4, 2),
            date(2026, 12, 31),
        )


class TestImportarPagamentos:
    def test_importa_e_bloqueia_reenvio_por_hash(self, tmp_path):
        arquivo = tmp_path / "pagamentos.json"
        eventos = [
            {
                "evento_id": "ev-001",
                "processo": "0012345-10.2019.8.26.0053",
                "valor": 15000.0,
                "data_pagamento": "2025-03-10",
                "tipo": "pagamento",
                "atualizado_em": "2025-03-10T10:00:00-03:00",
            },
            {
                "evento_id": "ev-001",
                "processo": "0012345-10.2019.8.26.0053",
                "valor": 15500.0,
                "data_pagamento": "2025-03-10",
                "tipo": "pagamento",
                "atualizado_em": "2025-03-11T09:00:00-03:00",
            },
            {
                "evento_id": "ev-002",
                "processo": "0012345-10.2019.8.26.0053",
                "valor": "2.500,50",
                "data_pagamento": "10/04/2025",
                "tipo": "pagamento",
                "atualizado_em": "2025-04-10T09:00:00-03:00",
            },
            {
                "evento_id": "ev-002",
                "processo": "0012345-10.2019.8.26.0053",
                "valor": "2.500,50",
                "data_pagamento": "10/04/2025",
                "tipo": "pagamento",
                "atualizado_em": "2025-04-10T09:00:00-03:00",
            },
            {
                "evento_id": "ev-099",
                "processo": "9999999-99.2020.8.26.0053",
                "valor": 100,
                "data_pagamento": "2025-05-01",
                "tipo": "pagamento",
                "atualizado_em": "2025-05-01T10:00:00-03:00",
            },
        ]
        arquivo.write_text(json.dumps(eventos), encoding="utf-8")
        conn = FakeConn(precatorios={"0012345-10.2019.8.26.0053": 1})

        primeiro = importador.importar_pagamentos(conn, arquivo)
        segundo = importador.importar_pagamentos(conn, arquivo)

        assert primeiro["status"] == "processado"
        assert primeiro["total_importados"] == 1
        assert primeiro["total_rejeitados"] == 4
        assert "ev-002" in conn.db["pagamentos"]
        assert conn.db["pagamentos"]["ev-002"]["valor"] == Decimal("2500.50")
        assert len(conn.db["staging"]) == 5
        assert segundo["status"] == "ja_importado"
        assert conn.commits == 1
        assert conn.rollbacks == 1

    def test_faz_rollback_quando_falha_no_meio(self, tmp_path):
        arquivo = tmp_path / "pagamentos.json"
        arquivo.write_text(
            json.dumps([
                {
                    "evento_id": "ev-001",
                    "processo": "0012345-10.2019.8.26.0053",
                    "valor": 100,
                    "data_pagamento": "2025-03-10",
                    "tipo": "pagamento",
                    "atualizado_em": "2025-03-10T10:00:00-03:00",
                }
            ]),
            encoding="utf-8",
        )
        conn = FakeConn(
            precatorios={"0012345-10.2019.8.26.0053": 1},
            falhar_em="INSERT INTO pagamento ",
        )

        with pytest.raises(RuntimeError, match="erro simulado"):
            importador.importar_pagamentos(conn, arquivo)

        assert conn.commits == 0
        assert conn.rollbacks == 1
