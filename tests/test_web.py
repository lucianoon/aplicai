"""Tela da demo: a API que o front usa (sessão, /run, aprovação), em modo demo e sem internet."""

import importlib

import pytest
from fastapi.testclient import TestClient

from copiloto_fatura import guardrails as g
from mock_core.store import STORE


@pytest.fixture()
def cliente(tmp_path, monkeypatch):
    for attr, nome in (("audit_path", "audit.jsonl"), ("consent_path", "c.json"), ("lembretes_path", "l.json")):
        monkeypatch.setattr(STORE, attr, tmp_path / nome)
    monkeypatch.setattr(g, "AUDIT_PATH", tmp_path / "g.jsonl")
    monkeypatch.setenv("COPILOTO_MODEL", "demo")
    STORE.reset()
    from copiloto_fatura import agent

    importlib.reload(agent)  # o servidor carrega o agente já importado: garante o modelo demo
    from web import servidor

    importlib.reload(servidor)
    yield TestClient(servidor.app)
    monkeypatch.undo()
    importlib.reload(agent)
    STORE.reset()


def _run(c, sessao, parte):
    r = c.post("/run", json={"appName": "copiloto_fatura", "userId": "demo", "sessionId": sessao,
                             "newMessage": {"role": "user", "parts": [parte]}})
    assert r.status_code == 200, r.text
    return r.json()


def _textos(eventos):
    return " ".join(p["text"] for e in eventos if e["author"] != "user" for p in e["content"].get("parts", []) if p.get("text"))


def _aprovacao(eventos):
    return next(p["functionCall"] for e in eventos for p in e["content"].get("parts", [])
                if p.get("functionCall", {}).get("name") == "adk_request_confirmation")


def test_pagina_e_personas(cliente):
    assert "Aplicaí" in cliente.get("/").text
    dados = cliente.get("/demo/personas").json()
    assert dados["modelo"] == "demo" and [p["id"] for p in dados["personas"]] == ["C001", "C002", "C003", "C004", "C005"]
    ana = dados["personas"][0]
    assert "PARAR" in ana["abertura"] and dados["personas"][1]["abertura"] is None  # Bruno não precisa de aviso


def test_conversa_com_aprovacao_pela_api(cliente):
    s = cliente.post("/apps/copiloto_fatura/users/demo/sessions",
                     json={"state": {"cliente_id": "C001", "primeiro_nome": "Ana"}}).json()["id"]
    assert "R$ 549,00" in _textos(_run(cliente, s, {"text": "Quero ver as opções"}))
    pedido = _aprovacao(_run(cliente, s, {"text": "Quero parcelar em 6x"}))
    assert "6x de R$ 418,12" in pedido["args"]["toolConfirmation"]["hint"]
    fim = _run(cliente, s, {"functionResponse": {"id": pedido["id"], "name": "adk_request_confirmation",
                                                  "response": {"confirmed": True}}})
    assert "Pronto: parcelei" in _textos(fim) and STORE.get_fatura("C001")["status"] == "parcelada"


def test_reiniciar_volta_ao_estado_inicial(cliente):
    STORE.parcelar_fatura("C001", 6, "k")
    STORE.registrar_consentimento("C001", "avisos_proativos", False)
    assert cliente.post("/demo/reiniciar").json()["status"] == "ok"
    assert STORE.get_fatura("C001")["status"] == "aberta" and STORE.consentiu("C001", "avisos_proativos")


def test_api_contas_e_diagnostico(cliente):
    res = cliente.get("/api/contas")
    assert res.status_code == 200
    contas = res.json()["contas"]
    assert len(contas) == 5
    diego = next(c for c in contas if c["cliente_id"] == "C004")
    assert diego["segmento"] == "Itaú Personnalité"
    assert diego["regime"] == "oportunidade_liquidez"

    res_diego = cliente.get("/api/conta/C004")
    assert res_diego.status_code == 200
    dados = res_diego.json()
    assert dados["nome"] == "Diego Takahashi"
    assert dados["diagnostico"]["elegivel_investimento"] is True
    assert dados["diagnostico"]["smart_card"]["tipo"] == "OPORTUNIDADE_CDB"


def _cotar(cliente, operacao, **corpo):
    res = cliente.post(f"/api/cotar/{operacao}", json=corpo)
    assert res.status_code == 200, res.text
    return res.json()


def _executar(cliente, operacao, cliente_id, token):
    return cliente.post(f"/api/executar/{operacao}", json={"cliente_id": cliente_id, "cotacao_token": token})


def test_api_execucoes_bancarias(cliente):
    # Aplicação no CDB: cotar não movimenta nada
    saldo = STORE.get_fluxo_previsto("C004")["saldo_atual"]
    cotada = _cotar(cliente, "investimento", cliente_id="C004", valor=5000.0, dias_permanencia=30)
    assert "R$ 5.000,00" in cotada["resumo"]
    assert STORE.get_fluxo_previsto("C004")["saldo_atual"] == saldo
    res_inv = _executar(cliente, "investimento", "C004", cotada["cotacao_token"])
    assert res_inv.status_code == 200
    body = res_inv.json()
    assert body["status"] == "sucesso"
    assert body["saldo_investido_novo"] == 5000.0
    assert "autenticacao_digital" in body

    # Resgate parcial
    cotada = _cotar(cliente, "resgate", cliente_id="C004", valor=2000.0)
    res_resg = _executar(cliente, "resgate", "C004", cotada["cotacao_token"])
    assert res_resg.status_code == 200
    assert res_resg.json()["saldo_investido_novo"] == 3000.0

    # Parcelamento C001
    cotada = _cotar(cliente, "parcelamento", cliente_id="C001", n_parcelas=3)
    res_parc = _executar(cliente, "parcelamento", "C001", cotada["cotacao_token"])
    assert res_parc.status_code == 200
    assert res_parc.json()["status"] == "sucesso"
    assert res_parc.json()["recibo"]["custo_total"] == cotada["cotacao"]["custo_total"]


def test_executar_exige_cotacao_aprovada(cliente):
    saldo = STORE.get_fluxo_previsto("C004")["saldo_atual"]
    # o pedido antigo, só com cliente e valor, não executa mais
    assert cliente.post("/api/executar/investimento", json={"cliente_id": "C004", "valor": 5000.0}).status_code == 422
    token = _cotar(cliente, "investimento", cliente_id="C004", valor=5000.0)["cotacao_token"]
    adulterado = token.replace("5000.0", "9000.0")
    assert adulterado != token
    for operacao, cid, t in (
        ("investimento", "C004", "forjada"),
        ("investimento", "C004", "[]"),
        ("investimento", "C004", adulterado),
        ("investimento", "C001", token),   # cotação de outro cliente
        ("resgate", "C004", token),        # cotação de outra operação
    ):
        res = _executar(cliente, operacao, cid, t)
        assert res.status_code == 400 and "nova cotação" in res.json()["detail"]
    assert STORE.get_fluxo_previsto("C004")["saldo_atual"] == saldo


def test_cotacao_expira_e_nao_serve_como_capacidade(cliente, monkeypatch):
    from copiloto_fatura import autorizacao

    token = _cotar(cliente, "investimento", cliente_id="C004", valor=5000.0)["cotacao_token"]
    with pytest.raises(ValueError):
        STORE.executar_autorizada("aplicar_cdb", "C004", {"valor": 5000.0}, token)
    agora = autorizacao.time.time()
    monkeypatch.setattr(autorizacao.time, "time", lambda: agora + autorizacao.VALIDADE_COTACAO_S + 1)
    assert _executar(cliente, "investimento", "C004", token).status_code == 400


def test_mesma_cotacao_nao_executa_duas_vezes(cliente):
    token = _cotar(cliente, "investimento", cliente_id="C004", valor=5000.0)["cotacao_token"]
    primeira = _executar(cliente, "investimento", "C004", token).json()
    segunda = _executar(cliente, "investimento", "C004", token).json()
    assert segunda["recibo"]["replay"] is True
    assert segunda["recibo"]["comprovante_id"] == primeira["recibo"]["comprovante_id"]
    assert STORE.get_investimentos("C004")["cdb_liquidez_diaria"] == 5000.0


def test_cotar_cliente_desconhecido(cliente):
    assert cliente.post("/api/cotar/resgate", json={"cliente_id": "X999", "valor": 10.0}).status_code == 404


def test_cliente_com_sobra_mas_sem_perfil_ve_card_de_perfil(cliente):
    dados = cliente.get("/api/conta/C005").json()["diagnostico"]
    assert dados["regime"] == "oportunidade_liquidez"
    assert dados["elegivel_investimento"] is False
    assert dados["smart_card"]["tipo"] == "ATUALIZAR_PERFIL"
    res = cliente.post("/api/cotar/investimento", json={"cliente_id": "C005", "valor": 1000.0})
    assert res.status_code == 400 and "PERFIL" in res.json()["detail"]


def test_api_investimento_respeita_colchao(cliente):
    saldo = STORE.get_fluxo_previsto("C004")["saldo_atual"]
    res = cliente.post("/api/cotar/investimento", json={"cliente_id": "C004", "valor": saldo})
    assert res.status_code == 400
    assert "capital livre" in res.json()["detail"]
    assert STORE.get_fluxo_previsto("C004")["saldo_atual"] == saldo
