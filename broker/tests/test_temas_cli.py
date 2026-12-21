# broker/tests/test_temas_cli.py — `campanha temas` e `campanha variedade` (PROD-4409).
#
# Mesma disciplina do test_campanha_cli.py: o mock entra no TRANSPORTE (`broker_client._req`).
# O que fica preso aqui é a rota e o payload que saem do CLI, e a regra de toda mudança de
# config da campanha: mostra o estado atual, pede confirmação, e sem "s" não grava nada.
import argparse
import contextlib
import io
import pathlib
import sys

import pytest

SCRIPTS = (pathlib.Path(__file__).resolve().parents[2]
           / "plugins" / "woow-news" / "skills" / "woow-news" / "scripts")
sys.path.insert(0, str(SCRIPTS))

import broker_client  # noqa: E402
import woow  # noqa: E402

STATUS = {"campanha": "daily-drops", "nome": "WooW! Daily Drops", "padrao": True,
          "ativa": True,
          "temas": [{"slug": "agentic-commerce", "descricao": "IA que compra"}],
          "variedade": {"max_por_edicao": 2, "janela_edicoes": 7, "limite_aparicoes": 2,
                        "penalidade": 15}}

RELATORIO = {"campanha": "daily-drops", "limite_pct": 30, "semanas": [
    {"inicio": "2026-12-07", "fim": "2026-12-13", "notas": 10, "edicoes": 2,
     "temas": {"agentic-commerce": {"notas": 4, "pct": 40.0},
               "video-ia": {"notas": 3, "pct": 30.0},
               "sem tema": {"notas": 3, "pct": 30.0}},
     "acima_do_limite": ["agentic-commerce"]},
    {"inicio": "2026-12-14", "fim": "2026-12-20", "notas": 0, "edicoes": 0, "temas": {},
     "acima_do_limite": []}]}


class BrokerFalso:
    def __init__(self):
        self.chamadas = []
        self.respostas = {}

    def _req(self, method, path, payload=None):
        self.chamadas.append({"method": method, "path": path, "payload": payload})
        return self.respostas.get(path.split("?")[0], {})

    def posts(self):
        return [c for c in self.chamadas if c["method"] == "POST"]


@pytest.fixture
def broker(monkeypatch):
    b = BrokerFalso()
    b.respostas["/campanhas/status"] = STATUS
    b.respostas["/campanhas/set"] = {"op": "?", "campanha": "daily-drops"}
    b.respostas["/campanhas/temas"] = RELATORIO
    monkeypatch.setattr(broker_client, "_req", b._req)
    return b


def _roda(fn, entrada="s", **args):
    buf = io.StringIO()
    respostas = iter([entrada])
    with contextlib.redirect_stdout(buf):
        import builtins
        orig = builtins.input
        builtins.input = lambda *_a: next(respostas, "")
        try:
            fn(argparse.Namespace(**args))
        finally:
            builtins.input = orig
    return buf.getvalue()


_T = dict(campanha=None, add=None, remover=None, descricao=None, relatorio=False,
          semanas=None, sim=False)
_V = dict(campanha=None, max_por_edicao=None, janela=None, limite=None, penalidade=None,
          sim=False)


def test_temas_sem_argumento_so_lista(broker):
    out = _roda(woow.cmd_campanha_temas, **_T)
    assert "agentic-commerce" in out and "IA que compra" in out
    assert broker.posts() == []


def test_temas_add_mostra_o_atual_confirma_e_grava(broker):
    out = _roda(woow.cmd_campanha_temas, **{**_T, "add": "video-ia",
                                             "descricao": "vídeo gerado por IA"})
    assert "agentic-commerce" in out  # mostrou a lista atual antes de perguntar
    assert broker.posts()[0]["path"] == "/campanhas/set"
    assert broker.posts()[0]["payload"] == {"op": "temas", "acao": "add", "slug": "video-ia",
                                            "descricao": "vídeo gerado por IA"}


def test_temas_add_sem_confirmacao_nao_grava(broker):
    _roda(woow.cmd_campanha_temas, entrada="n", **{**_T, "add": "video-ia",
                                                    "descricao": "d"})
    assert broker.posts() == []


def test_temas_add_com_sim_nao_pergunta(broker):
    _roda(woow.cmd_campanha_temas, entrada="n", **{**_T, "add": "video-ia",
                                                    "descricao": "d", "sim": True})
    assert len(broker.posts()) == 1


def test_temas_add_sem_descricao_para_antes_de_chamar(broker):
    with pytest.raises(SystemExit):
        _roda(woow.cmd_campanha_temas, **{**_T, "add": "video-ia"})
    assert broker.posts() == []


def test_temas_remover_manda_a_acao(broker):
    _roda(woow.cmd_campanha_temas, **{**_T, "remover": "agentic-commerce",
                                       "campanha": "daily-drops"})
    assert broker.posts()[0]["payload"] == {"op": "temas", "acao": "remover",
                                            "slug": "agentic-commerce",
                                            "campanha": "daily-drops"}


def test_relatorio_pede_a_rota_com_semanas_e_acusa_o_limite(broker):
    out = _roda(woow.cmd_campanha_temas, **{**_T, "relatorio": True, "semanas": 2})
    rota = next(c["path"] for c in broker.chamadas if c["path"].startswith("/campanhas/temas"))
    assert "semanas=2" in rota
    assert "40.0%" in out or "40%" in out
    assert "acima de 30%" in out
    assert broker.posts() == []


def test_variedade_sem_argumento_mostra(broker):
    out = _roda(woow.cmd_campanha_variedade, **_V)
    assert "15" in out and "7" in out
    assert broker.posts() == []


def test_variedade_manda_so_o_que_veio(broker):
    _roda(woow.cmd_campanha_variedade, **{**_V, "max_por_edicao": 1, "penalidade": 20})
    assert broker.posts()[0]["payload"] == {"op": "variedade", "max_por_edicao": 1,
                                            "penalidade": 20}


def test_variedade_sem_confirmacao_nao_grava(broker):
    _roda(woow.cmd_campanha_variedade, entrada="", **{**_V, "janela": 5})
    assert broker.posts() == []


def test_subcomandos_novos_estao_ligados():
    p = woow.monta_parser()
    a = p.parse_args(["campanha", "temas", "--add", "video-ia", "--descricao", "d"])
    assert a.fn is woow.cmd_campanha_temas
    b = p.parse_args(["campanha", "variedade", "--penalidade", "10"])
    assert b.fn is woow.cmd_campanha_variedade and b.penalidade == 10


def test_status_mostra_temas_e_variedade(broker):
    base = {"regra": {}, "fontes": {}, "formato": {}, "entrega": {}, "agenda": {},
            "memoria": {}, "edicoes": {}}
    broker.respostas["/campanhas/status"] = {**base, **STATUS}
    out = _roda(woow.cmd_campanha_status, campanha=None)
    assert "Temas" in out and "agentic-commerce" in out
    assert "Variedade" in out


# ================================================================ regras (2/3)
_R = dict(campanha=None, add=None, pontos=None, editar=None, texto=None, remover=None,
          sim=False)


def _com_regras(broker):
    broker.respostas["/campanhas/status"] = {**STATUS, "regras": [
        {"id": "r1", "texto": "marca brasileira de moda", "pontos": 10,
         "por": "patrick@metakosmos.com.br", "em": "2026-12-21T16:00:00-03:00"}]}


def test_regras_sem_argumento_lista_com_autor(broker):
    _com_regras(broker)
    out = _roda(woow.cmd_campanha_regras, **_R)
    assert "r1" in out and "+10" in out and "patrick@metakosmos.com.br" in out
    assert broker.posts() == []


def test_regras_add_confirma_e_manda(broker):
    _com_regras(broker)
    _roda(woow.cmd_campanha_regras, **{**_R, "add": "só opinião, sem fato novo",
                                        "pontos": -15})
    assert broker.posts()[0]["payload"] == {"op": "regras", "acao": "add",
                                            "texto": "só opinião, sem fato novo",
                                            "pontos": -15}


def test_regras_add_sem_pontos_para_antes(broker):
    with pytest.raises(SystemExit):
        _roda(woow.cmd_campanha_regras, **{**_R, "add": "x"})
    assert broker.posts() == []


def test_regras_editar_manda_so_o_que_veio(broker):
    _com_regras(broker)
    _roda(woow.cmd_campanha_regras, **{**_R, "editar": "r1", "pontos": 5})
    assert broker.posts()[0]["payload"] == {"op": "regras", "acao": "editar", "id": "r1",
                                            "pontos": 5}


def test_regras_remover_sem_confirmar_nao_grava(broker):
    _com_regras(broker)
    _roda(woow.cmd_campanha_regras, entrada="n", **{**_R, "remover": "r1"})
    assert broker.posts() == []


def test_regras_subcomando_ligado():
    a = woow.monta_parser().parse_args(["campanha", "regras", "--add", "x", "--pontos", "-5"])
    assert a.fn is woow.cmd_campanha_regras and a.pontos == -5


# ============================================================ fechamento (3/3)
_F = dict(campanha=None, ligar=False, desligar=False, catalogo=None, titulo=None, utm=None,
          conferir=False, sim=False)
URL_CAT = "https://storage.googleapis.com/mk-woow-news-public/catalogo/leia-tambem.json"


def _com_fechamento(broker, **kw):
    broker.respostas["/campanhas/status"] = {**STATUS, "fechamento": {
        "ligado": False, "titulo": "Leia também na mK", "catalogo_url": "",
        "utm": "utm_source=newsletter&utm_content={data}", **kw}}


def test_fechamento_sem_argumento_mostra(broker):
    _com_fechamento(broker)
    out = _roda(woow.cmd_campanha_fechamento, **_F)
    assert "desligado" in out and "Leia também na mK" in out
    assert broker.posts() == []


def test_fechamento_ligar_com_catalogo(broker):
    _com_fechamento(broker)
    _roda(woow.cmd_campanha_fechamento, **{**_F, "ligar": True, "catalogo": URL_CAT})
    assert broker.posts()[0]["payload"] == {"op": "fechamento", "ligado": True,
                                            "catalogo_url": URL_CAT}


def test_fechamento_ligar_e_desligar_juntos_para(broker):
    with pytest.raises(SystemExit):
        _roda(woow.cmd_campanha_fechamento, **{**_F, "ligar": True, "desligar": True})


def test_fechamento_sem_confirmar_nao_grava(broker):
    _com_fechamento(broker)
    _roda(woow.cmd_campanha_fechamento, entrada="n", **{**_F, "titulo": "Mais da mK"})
    assert broker.posts() == []


def test_conferir_catalogo_aponta_o_que_esta_fora(broker, monkeypatch):
    import json as _json
    _com_fechamento(broker, catalogo_url=URL_CAT)
    cat = {"itens": [
        {"titulo": "A", "url": "https://metakosmos.com.br/a", "tipo": "artigo",
         "temas": ["agentic-commerce"]},
        {"titulo": "B", "url": "https://metakosmos.com.br/b", "tipo": "mkase",
         "temas": ["tema-que-nao-existe"]},
        {"titulo": "C", "url": "http://metakosmos.com.br/c", "tipo": "artigo", "temas": []}]}
    monkeypatch.setattr(woow, "_baixa_json", lambda url: _json.loads(_json.dumps(cat)))
    out = _roda(woow.cmd_campanha_fechamento, **{**_F, "conferir": True})
    assert "2 item(ns) válido(s)" in out
    assert "1 fora do contrato" in out
    assert "tema-que-nao-existe" in out
    assert broker.posts() == []


def test_fechamento_subcomando_ligado():
    a = woow.monta_parser().parse_args(["campanha", "fechamento", "--ligar",
                                        "--catalogo", URL_CAT])
    assert a.fn is woow.cmd_campanha_fechamento and a.ligar is True
