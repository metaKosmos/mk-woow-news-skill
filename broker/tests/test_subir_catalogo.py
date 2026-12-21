"""Operador sobe o catálogo do "Leia também na mK" pela skill (PROD-4453).

O bloco lê um JSON público no bucket `mk-woow-news-public`, e quem opera a News não tem papel
no projeto GCP. O broker, que já grava nesse bucket, recebe o arquivo do operador, confere pelo
contrato do bloco e publica em `catalogo/<campanha>.json`.

Decisões que estes testes prendem:
- item fora do contrato recusa o arquivo INTEIRO e diz qual item e por quê: nada é publicado
  pela metade, porque o operador acharia que a lista nova está no ar;
- a campanha passa a apontar para o arquivo publicado, mas ligar o bloco continua separado;
- tema do catálogo que a campanha não tem vira aviso, não recusa;
- rota de operador, sem papel no GCP.
"""
import argparse
import contextlib
import io
import json
import pathlib
import sys

import pytest

BROKER = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = BROKER.parent / "plugins" / "woow-news" / "skills" / "woow-news" / "scripts"
sys.path.insert(0, str(BROKER))
sys.path.insert(0, str(SCRIPTS))

import broker_client  # noqa: E402
import main  # noqa: E402
import orchestrator  # noqa: E402
import woow  # noqa: E402
from state_manager import CAMPANHA_PADRAO, LocalStore, StateManager  # noqa: E402

PATRICK = "patrick@metakosmos.com.br"
ITENS = [
    {"titulo": "Provador virtual na prática", "url": "https://metakosmos.com.br/blog/provador",
     "tipo": "artigo", "temas": ["provador-virtual"]},
    {"titulo": "mKase Renner", "url": "https://metakosmos.com.br/mkases/renner",
     "tipo": "mkase", "temas": ["varejo-moda", "provador-virtual"]},
]


@pytest.fixture
def sm(tmp_path, monkeypatch):
    s = StateManager(LocalStore(tmp_path))
    monkeypatch.setattr(orchestrator, "_sm", lambda: s)
    return s


@pytest.fixture
def bucket(monkeypatch):
    """O que foi gravado no bucket público: {chave: (corpo, content_type, cache_control)}."""
    gravado = {}

    def _grava(chave, corpo, content_type, cache_control):
        gravado[chave] = (corpo, content_type, cache_control)
    monkeypatch.setattr(orchestrator, "_grava_publico", _grava)
    return gravado


def _temas(*slugs):
    for s in slugs:
        orchestrator.set_curadoria({"op": "temas", "acao": "add", "slug": s,
                                    "descricao": s, "_email": PATRICK})


def _sobe(catalogo, **kw):
    return orchestrator.subir_catalogo({"catalogo": catalogo, "_email": PATRICK, **kw})


def _fech(sm, slug=CAMPANHA_PADRAO):
    return orchestrator._fechamento_da_campanha(
        orchestrator.get_curadoria(sm)["campanhas"][slug])


# =========================================================================== broker
def test_sobe_publica_no_bucket_e_aponta_a_campanha(sm, bucket):
    _temas("provador-virtual", "varejo-moda")
    r = _sobe({"itens": ITENS})
    chave = f"catalogo/{CAMPANHA_PADRAO}.json"
    assert list(bucket) == [chave]
    corpo, ctype, cache = bucket[chave]
    doc = json.loads(corpo)
    assert [i["url"] for i in doc["itens"]] == [i["url"] for i in ITENS]
    assert PATRICK not in corpo  # o arquivo é público: e-mail de quem subiu não vai nele
    assert orchestrator.get_curadoria(sm)["campanhas"][CAMPANHA_PADRAO]["fechamento"]["por"] \
        == PATRICK
    assert ctype.startswith("application/json")
    assert "no-cache" in cache  # o broker baixa na hora do generate, não pode ler cópia velha
    url = f"https://storage.googleapis.com/{orchestrator.PUBLIC_BUCKET}/{chave}"
    assert r["url"] == url and r["itens"] == 2
    assert _fech(sm)["catalogo_url"] == url


def test_subir_nao_liga_o_bloco(sm, bucket):
    _sobe({"itens": ITENS})
    assert _fech(sm)["ligado"] is False


def test_lista_solta_tambem_vale(sm, bucket):
    assert _sobe(ITENS)["itens"] == 2


@pytest.mark.parametrize("item,trecho", [
    ({**ITENS[0], "tipo": "video"}, "tipo"),
    ({**ITENS[0], "url": "http://metakosmos.com.br/a"}, "url"),
    ({**ITENS[0], "titulo": "  "}, "titulo"),
    ({**ITENS[0], "temas": "provador-virtual"}, "temas"),
    ({**ITENS[0], "temas": []}, "temas"),
    ("não é objeto", "objeto"),
])
def test_item_fora_do_contrato_recusa_tudo_e_diz_qual(sm, bucket, item, trecho):
    with pytest.raises(orchestrator.EntradaInvalida) as e:
        _sobe({"itens": [ITENS[1], item]})
    msg = str(e.value)
    assert "item 2" in msg and trecho in msg
    assert bucket == {}
    assert _fech(sm)["catalogo_url"] == ""


@pytest.mark.parametrize("cat", [{"itens": []}, [], {"outra": 1}, "texto", None])
def test_catalogo_vazio_ou_sem_lista_e_recusado(sm, bucket, cat):
    with pytest.raises(orchestrator.EntradaInvalida):
        _sobe(cat)
    assert bucket == {}


def test_catalogo_grande_demais_e_recusado(sm, bucket, monkeypatch):
    monkeypatch.setattr(orchestrator, "CATALOGO_MAX_BYTES", 200)
    with pytest.raises(orchestrator.EntradaInvalida) as e:
        _sobe({"itens": ITENS * 5})
    assert "grande" in str(e.value)
    assert bucket == {}


def test_tema_que_a_campanha_nao_tem_vira_aviso(sm, bucket):
    _temas("provador-virtual")
    r = _sobe({"itens": ITENS})
    assert r["temas_fora_da_campanha"] == ["varejo-moda"]
    assert bucket  # publicou mesmo assim


def test_temas_da_campanha_sem_link_aparecem(sm, bucket):
    _temas("provador-virtual", "varejo-moda", "live-commerce")
    assert _sobe({"itens": ITENS})["temas_sem_link"] == ["live-commerce"]


def test_campanha_inexistente_e_recusada(sm, bucket):
    with pytest.raises(orchestrator.EntradaInvalida):
        _sobe({"itens": ITENS}, campanha="nao-existe")
    assert bucket == {}


def test_cada_campanha_tem_o_proprio_arquivo(sm, bucket):
    orchestrator.set_curadoria({"op": "criar", "campanha": "woow-beauty", "_email": PATRICK})
    _sobe({"itens": ITENS}, campanha="woow-beauty")
    assert list(bucket) == ["catalogo/woow-beauty.json"]
    assert _fech(sm, "woow-beauty")["catalogo_url"].endswith("/catalogo/woow-beauty.json")
    assert _fech(sm)["catalogo_url"] == ""


def test_falha_ao_gravar_no_bucket_nao_muda_a_campanha(sm, monkeypatch):
    def _quebra(*a, **k):
        raise OSError("sem permissão")
    monkeypatch.setattr(orchestrator, "_grava_publico", _quebra)
    with pytest.raises(OSError):
        _sobe({"itens": ITENS})
    assert _fech(sm)["catalogo_url"] == ""


def test_rota_e_de_operador():
    assert main.authorize(PATRICK, "/campanhas/catalogo", {"david@metakosmos.com.br"},
                          {PATRICK})
    assert "/campanhas/catalogo" not in main.ADMIN_ONLY


# ============================================================================== CLI
class BrokerFalso:
    def __init__(self):
        self.chamadas = []

    def _req(self, method, path, payload=None):
        self.chamadas.append({"method": method, "path": path, "payload": payload})
        if path.startswith("/campanhas/status"):
            return {"campanha": "daily-drops", "temas": [{"slug": "provador-virtual"}],
                    "fechamento": {"ligado": False, "titulo": "Leia também na mK",
                                   "catalogo_url": "", "utm": "utm_content={data}"}}
        if path == "/campanhas/catalogo":
            return {"campanha": "daily-drops", "itens": 2,
                    "url": "https://storage.googleapis.com/b/catalogo/daily-drops.json",
                    "temas_fora_da_campanha": ["varejo-moda"], "temas_sem_link": []}
        return {}

    def posts(self):
        return [c for c in self.chamadas if c["method"] == "POST"]


@pytest.fixture
def broker(monkeypatch):
    b = BrokerFalso()
    monkeypatch.setattr(broker_client, "_req", b._req)
    return b


_F = dict(campanha=None, ligar=False, desligar=False, catalogo=None, titulo=None, utm=None,
          conferir=False, sim=False, subir_catalogo=None)


def _roda(entrada="s", **args):
    buf = io.StringIO()
    respostas = iter([entrada])
    import builtins
    orig = builtins.input
    builtins.input = lambda *_a: next(respostas, "")
    try:
        with contextlib.redirect_stdout(buf):
            woow.cmd_campanha_fechamento(argparse.Namespace(**{**_F, **args}))
    finally:
        builtins.input = orig
    return buf.getvalue()


def test_cli_sobe_o_arquivo_e_mostra_o_resultado(broker, tmp_path):
    arq = tmp_path / "cat.json"
    arq.write_text(json.dumps({"itens": ITENS}), encoding="utf-8")
    out = _roda(subir_catalogo=str(arq))
    post = broker.posts()
    assert post[0]["path"] == "/campanhas/catalogo"
    assert post[0]["payload"]["catalogo"] == {"itens": ITENS}
    assert "2 item(ns)" in out and "varejo-moda" in out
    assert "--ligar" in out  # lembra que publicar não liga


def test_cli_sem_confirmar_nao_sobe(broker, tmp_path):
    arq = tmp_path / "cat.json"
    arq.write_text(json.dumps(ITENS), encoding="utf-8")
    _roda(entrada="n", subir_catalogo=str(arq))
    assert broker.posts() == []


@pytest.mark.parametrize("conteudo", ["{podre", None])
def test_cli_arquivo_ilegivel_ou_ausente_para_sem_chamar_o_broker(broker, tmp_path, conteudo):
    arq = tmp_path / "cat.json"
    if conteudo is not None:
        arq.write_text(conteudo, encoding="utf-8")
    with pytest.raises(SystemExit):
        _roda(subir_catalogo=str(arq))
    assert broker.posts() == []


def test_cli_subir_nao_combina_com_outras_mudancas(broker, tmp_path):
    arq = tmp_path / "cat.json"
    arq.write_text(json.dumps(ITENS), encoding="utf-8")
    with pytest.raises(SystemExit):
        _roda(subir_catalogo=str(arq), catalogo="https://exemplo.com/c.json")
    assert broker.posts() == []


def test_cli_subcomando_ligado():
    a = woow.monta_parser().parse_args(["campanha", "fechamento", "--subir-catalogo", "x.json"])
    assert a.fn is woow.cmd_campanha_fechamento and a.subir_catalogo == "x.json"
