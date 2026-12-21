"""Bloco de fechamento "Leia também na mK" (PROD-4409, pedido 2 do Patrick, 3/3).

O e-mail levou 8 visitas ao site em 28 dias: os únicos links eram das fontes. O bloco fecha a
edição com UM link da mK (artigo do blog ou mKase) do mesmo tema da manchete, antes do CTA do
WhatsApp, com UTM.

Decisões que estes testes prendem:
- a escolha é por IGUALDADE de tema, sem chamada de modelo: tema da manchete; se nenhum item
  do catálogo bater, o da nota de maior score; sem igualdade, o bloco não sai;
- o mesmo link não volta em edições próximas;
- catálogo ausente, ilegível ou vazio faz o bloco não sair e registra o motivo, e NUNCA
  derruba a edição;
- o bloco fica no template, fora do JSON que o Escritor escreve.
"""
import json
import pathlib
import sys
import urllib.parse

import pytest

BROKER = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BROKER))
sys.path.insert(0, str(BROKER / "pipeline"))

import generate_content as gc  # noqa: E402
import orchestrator  # noqa: E402
from state_manager import CAMPANHA_PADRAO, LocalStore, StateManager  # noqa: E402

UTM = ("utm_source=newsletter&utm_medium=email&utm_campaign=woow-daily-drops"
       "&utm_content={data}")
CATALOGO = [
    {"titulo": "Como o provador virtual muda a conversão", "tipo": "artigo",
     "url": "https://metakosmos.com.br/blog/provador-virtual", "temas": ["provador-virtual"]},
    {"titulo": "mKase Renner", "tipo": "mkase",
     "url": "https://metakosmos.com.br/mkases/renner?ref=lista", "temas": ["varejo-moda",
                                                                          "provador-virtual"]},
    {"titulo": "Agentes de IA no varejo", "tipo": "artigo",
     "url": "https://metakosmos.com.br/blog/agentes", "temas": ["agentic-commerce"]},
]


def _fech(**kw):
    base = {"ligado": True, "titulo": "Leia também na mK", "utm": UTM, "data": "2026-12-22",
            "catalogo": CATALOGO, "erro": "", "links_recentes": []}
    return {**base, **kw}


def _prov(*temas):
    return {"itens": [{"campo": gc.BLOCK_FIELDS[i], "source_id": i, "tema": t}
                      for i, t in enumerate(temas)]}


def _pool(*scores):
    return [{"id": i, "score": s} for i, s in enumerate(scores)]


# ================================================================== escolha do link
def test_escolhe_pelo_tema_da_manchete():
    f = gc.escolhe_fechamento(_fech(), _prov("provador-virtual", "agentic-commerce"),
                              _pool(90, 80))
    assert f["saiu"] is True and f["origem"] == "manchete"
    assert f["titulo"] == "Como o provador virtual muda a conversão"
    assert f["url_base"] == "https://metakosmos.com.br/blog/provador-virtual"
    assert f["tema"] == "provador-virtual" and f["tipo"] == "artigo"
    assert f["titulo_bloco"] == "Leia também na mK"


def test_url_sai_com_utm_e_a_data_da_edicao():
    f = gc.escolhe_fechamento(_fech(), _prov("provador-virtual"), _pool(90))
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(f["url"]).query))
    assert q == {"utm_source": "newsletter", "utm_medium": "email",
                 "utm_campaign": "woow-daily-drops", "utm_content": "2026-12-22"}


def test_utm_preserva_a_query_que_o_link_ja_tem():
    f = gc.escolhe_fechamento(_fech(), _prov("varejo-moda"), _pool(90))
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(f["url"]).query))
    assert q["ref"] == "lista" and q["utm_content"] == "2026-12-22"


def test_sem_igualdade_na_manchete_usa_a_nota_de_maior_score():
    """A manchete é de video-ia (nada no catálogo); a nota de maior score do dia é a
    secundária 2 (agentic-commerce), e é ela que decide."""
    f = gc.escolhe_fechamento(_fech(), _prov("video-ia", "busca-ia", "agentic-commerce"),
                              _pool(70, 60, 95))
    assert f["saiu"] is True and f["origem"] == "maior_score"
    assert f["tema"] == "agentic-commerce"


def test_sem_igualdade_nenhuma_o_bloco_nao_sai():
    f = gc.escolhe_fechamento(_fech(), _prov("video-ia", "busca-ia"), _pool(90, 80))
    assert f == {"saiu": False, "motivo": "sem_tema_no_catalogo"}


def test_nao_repete_link_de_edicao_proxima():
    recentes = ["https://metakosmos.com.br/blog/provador-virtual"]
    f = gc.escolhe_fechamento(_fech(links_recentes=recentes), _prov("provador-virtual"),
                              _pool(90))
    # o primeiro do tema já saiu; o próximo do mesmo tema entra
    assert f["titulo"] == "mKase Renner"


def test_so_links_recentes_no_tema_nao_sai_e_diz_por_que():
    recentes = ["https://metakosmos.com.br/blog/agentes"]
    f = gc.escolhe_fechamento(_fech(links_recentes=recentes), _prov("agentic-commerce"),
                              _pool(90))
    assert f == {"saiu": False, "motivo": "so_links_recentes"}


def test_edicao_sem_tema_nao_tem_bloco():
    f = gc.escolhe_fechamento(_fech(), _prov("", ""), _pool(90, 80))
    assert f == {"saiu": False, "motivo": "edicao_sem_tema"}


@pytest.mark.parametrize("fech,motivo", [
    (_fech(catalogo=None, erro="catalogo_inacessivel"), "catalogo_inacessivel"),
    (_fech(catalogo=None, erro=""), "catalogo_ausente"),
    (_fech(catalogo=[]), "catalogo_vazio"),
])
def test_catalogo_ruim_nao_sai_e_registra(fech, motivo):
    f = gc.escolhe_fechamento(fech, _prov("provador-virtual"), _pool(90))
    assert f == {"saiu": False, "motivo": motivo}


def test_desligado_ou_sem_config_nao_registra_nada():
    assert gc.escolhe_fechamento(None, _prov("provador-virtual"), _pool(90)) is None
    assert gc.escolhe_fechamento(_fech(ligado=False), _prov("provador-virtual"),
                                 _pool(90)) is None


# ============================================================== leitura do catálogo
def test_catalogo_valida_cada_item():
    bruto = {"atualizado_em": "2026-12-21", "itens": CATALOGO + [
        {"titulo": "sem url", "tipo": "artigo", "temas": ["x"]},
        {"titulo": "http", "tipo": "artigo", "url": "http://x.com/a", "temas": ["x"]},
        {"titulo": "tipo", "tipo": "video", "url": "https://x.com/a", "temas": ["x"]},
        {"titulo": "temas", "tipo": "artigo", "url": "https://x.com/a", "temas": "x"},
        "lixo"]}
    itens, descartados = orchestrator._valida_catalogo(bruto)
    assert itens == CATALOGO
    assert descartados == 5


def test_catalogo_aceita_lista_solta():
    itens, _ = orchestrator._valida_catalogo(CATALOGO)
    assert len(itens) == 3


class _Resp:
    def __init__(self, corpo):
        self.corpo = corpo

    def read(self, n=-1):
        return self.corpo

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_carrega_catalogo_ok(monkeypatch):
    monkeypatch.setattr(orchestrator, "_abre_catalogo",
                        lambda req, timeout: _Resp(json.dumps({"itens": CATALOGO}).encode()))
    itens, erro = orchestrator._carrega_catalogo("https://storage.googleapis.com/b/c.json")
    assert len(itens) == 3 and erro == ""


@pytest.mark.parametrize("comportamento,motivo", [
    ("rede", "catalogo_inacessivel"), ("podre", "catalogo_ilegivel"),
    ("vazio", "catalogo_vazio")])
def test_carrega_catalogo_nunca_levanta(monkeypatch, comportamento, motivo):
    def _abre(req, timeout):
        if comportamento == "rede":
            raise OSError("sem rede")
        return _Resp(b"{podre" if comportamento == "podre" else b'{"itens": []}')
    monkeypatch.setattr(orchestrator, "_abre_catalogo", _abre)
    itens, erro = orchestrator._carrega_catalogo("https://storage.googleapis.com/b/c.json")
    assert itens is None and erro == motivo


# ======================================================================== config
def _local_sm(tmp_path, monkeypatch):
    sm = StateManager(LocalStore(tmp_path))
    monkeypatch.setattr(orchestrator, "_sm", lambda: sm)
    return sm


def _set(**kw):
    return orchestrator.set_curadoria({"op": "fechamento",
                                       "_email": "patrick@metakosmos.com.br", **kw})


def _cfg(sm, slug=CAMPANHA_PADRAO):
    return orchestrator._fechamento_da_campanha(orchestrator.get_curadoria(sm)["campanhas"][slug])


URL_CAT = "https://storage.googleapis.com/mk-woow-news-public/catalogo/leia-tambem.json"


def test_default_e_desligado_com_titulo_e_utm(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    f = _cfg(sm)
    assert f["ligado"] is False
    assert f["titulo"] == "Leia também na mK"
    assert "utm_content={data}" in f["utm"]


def test_liga_com_catalogo(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set(catalogo_url=URL_CAT, ligado=True)
    f = _cfg(sm)
    assert f["ligado"] is True and f["catalogo_url"] == URL_CAT
    assert f["por"] == "patrick@metakosmos.com.br"


def test_ligar_sem_catalogo_e_recusado(tmp_path, monkeypatch):
    _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        _set(ligado=True)


@pytest.mark.parametrize("kw", [dict(catalogo_url="http://x.com/c.json"),
                                dict(catalogo_url="ftp://x"), dict(titulo=""),
                                dict(catalogo_url="https://169.254.169.254/x"),
                                dict(catalogo_url="https://metadata.google.internal/x"),
                                dict(titulo="x" * 61), dict(utm="utm source=x"),
                                dict(utm="x" * 301), dict(ligado="sim"), dict()])
def test_config_invalida_e_recusada(tmp_path, monkeypatch, kw):
    _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        _set(**kw)


def test_status_mostra_o_fechamento(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set(catalogo_url=URL_CAT, ligado=True)
    st = orchestrator.get_campanha_status({}, sm)
    assert st["fechamento"]["ligado"] is True


def test_links_recentes_vem_das_edicoes_anteriores_da_campanha(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    for d, url in (("2026-12-18", "https://a"), ("2026-12-19", None), ("2026-12-20", "https://b"),
                   ("2026-12-23", "https://depois")):
        patch = {"stage": "sent", "date": d}
        if url:
            patch["fechamento"] = {"saiu": True, "url_base": url}
        sm.upsert_edition(d, patch)
    assert orchestrator._links_recentes(sm, CAMPANHA_PADRAO, "2026-12-22", 7) == \
        ["https://a", "https://b"]
    assert orchestrator._links_recentes(sm, CAMPANHA_PADRAO, "2026-12-22", 1) == ["https://b"]


def test_fechamento_da_edicao_desligado_nao_busca_catalogo(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)

    def _nao(*a, **k):
        raise AssertionError("não devia buscar")
    monkeypatch.setattr(orchestrator, "_carrega_catalogo", _nao)
    assert orchestrator._fechamento_da_edicao("2026-12-22", sm) == {"ligado": False}


def test_fechamento_da_edicao_ligado_monta_o_arquivo(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set(catalogo_url=URL_CAT, ligado=True)
    monkeypatch.setattr(orchestrator, "_carrega_catalogo", lambda url: (CATALOGO, ""))
    f = orchestrator._fechamento_da_edicao("2026-12-22", sm)
    assert f["ligado"] is True and f["data"] == "2026-12-22"
    assert f["catalogo"] == CATALOGO and f["erro"] == ""
    assert f["links_recentes"] == []


def test_fechamento_da_edicao_nunca_levanta(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    monkeypatch.setattr(sm, "get_state", lambda *a: (_ for _ in ()).throw(RuntimeError("x")))
    assert orchestrator._fechamento_da_edicao("2026-12-22", sm) == {"ligado": False}


# ======================================================================== template
def _tpl(monkeypatch):
    import render_newsletter as rn
    monkeypatch.setattr(rn, "TEMPLATES", BROKER / "templates")
    return rn.jinja_env().get_template(rn.TEMPLATE_DEFAULT)


def test_template_mostra_o_bloco_antes_do_cta(monkeypatch):
    f = gc.escolhe_fechamento(_fech(), _prov("provador-virtual"), _pool(90))
    html = _tpl(monkeypatch).render(content={"manchete": {"headline": "h", "corpo": "c"},
                                             "sumario": []},
                                    fechamento=f, unsubscribe_url="u")
    assert "Leia também na mK" in html
    assert "Como o provador virtual muda a conversão" in html
    assert html.index("Leia também na mK") < html.index("wa.me/")
    assert 'href="https://metakosmos.com.br/blog/provador-virtual?utm_source=newsletter' in html


def test_template_sem_bloco_quando_nao_saiu(monkeypatch):
    for f in (None, {"saiu": False, "motivo": "sem_tema_no_catalogo"}):
        html = _tpl(monkeypatch).render(content={"manchete": {"headline": "h", "corpo": "c"},
                                                 "sumario": []},
                                        fechamento=f, unsubscribe_url="u")
        assert "Leia também" not in html


def test_titulo_do_catalogo_e_escapado(monkeypatch):
    """O catálogo vem de fora do broker. Autoescape está off no render, e um título com tag
    viraria HTML vivo no e-mail."""
    cat = [{"titulo": "<script>x</script> & cia", "tipo": "artigo",
            "url": "https://metakosmos.com.br/a\"onmouseover=\"x", "temas": ["t"]}]
    f = gc.escolhe_fechamento(_fech(catalogo=cat), _prov("t"), _pool(90))
    html = _tpl(monkeypatch).render(content={"manchete": {"headline": "h", "corpo": "c"},
                                             "sumario": []},
                                    fechamento=f, unsubscribe_url="u")
    assert "<script>x" not in html and "&lt;script&gt;" in html
    assert '"onmouseover' not in html


# ================================================================ estágio generate
def _roda_generate(tmp_path, monkeypatch, fechamento, health=None):
    sm = StateManager(LocalStore(tmp_path))
    if health:
        sm.upsert_edition("2026-12-22", {"health": health})
    wd = tmp_path / "wd"
    (wd / "renders").mkdir(parents=True)
    (wd / "content").mkdir()
    (wd / "config").mkdir()

    def _fake_run(w, script, args):
        if script == "generate_content.py":
            (w / "content" / "2026-12-22.json").write_text(json.dumps(
                {"meta": {"subject": "S", "edition_date": "2026-12-22"}, "content": {},
                 "provenance": {"publicados": 3, "itens": []}, "fechamento": fechamento}),
                encoding="utf-8")
            (w / "content" / "2026-12-22.usage.json").write_text("{}", encoding="utf-8")
        return ""

    monkeypatch.setattr(orchestrator, "_sm", lambda: sm)
    monkeypatch.setattr(orchestrator, "_workdir", lambda ed: wd)
    monkeypatch.setattr(orchestrator, "_restore_content", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_run_script", _fake_run)
    monkeypatch.setattr(orchestrator, "_publish_edition_html",
                        lambda s, w, ed, src, by="": (f"https://pub/{ed}.html", ""))
    out = orchestrator.run_stage("2026-12-22", "generate", {})
    return out, sm.get_state("2026-12-22")


def test_bloco_que_saiu_fica_no_estado(tmp_path, monkeypatch):
    f = {"saiu": True, "url_base": "https://metakosmos.com.br/blog/a", "titulo": "A"}
    out, st = _roda_generate(tmp_path, monkeypatch, f)
    assert st["fechamento"] == f and out["fechamento"] == f
    assert "fechamento" not in (st.get("health") or {})


def test_bloco_que_nao_saiu_vai_para_o_health_sem_apagar_a_pesquisa(tmp_path, monkeypatch):
    out, st = _roda_generate(tmp_path, monkeypatch,
                             {"saiu": False, "motivo": "catalogo_inacessivel"},
                             health={"barrados": 2, "candidates": 40})
    assert st["health"]["fechamento"] == "catalogo_inacessivel"
    assert st["health"]["barrados"] == 2 and st["health"]["candidates"] == 40
    assert st["stage"] == "ready"


def test_bloco_desligado_nao_grava_nada(tmp_path, monkeypatch):
    out, st = _roda_generate(tmp_path, monkeypatch, None)
    assert st.get("fechamento") is None
    assert "fechamento" not in (st.get("health") or {})


def test_generate_grava_o_arquivo_do_bloco_no_workdir(tmp_path, monkeypatch):
    lido = {}

    def _fake_run(w, script, args):
        if script == "generate_content.py":
            lido.update(json.loads((w / "config" / "fechamento.json").read_text()))
        raise RuntimeError("para aqui")

    sm = StateManager(LocalStore(tmp_path))
    orchestrator_set = orchestrator.set_curadoria
    monkeypatch.setattr(orchestrator, "_sm", lambda: sm)
    orchestrator_set({"op": "fechamento", "catalogo_url": URL_CAT, "ligado": True})
    wd = tmp_path / "wd"
    (wd / "content").mkdir(parents=True)
    monkeypatch.setattr(orchestrator, "_workdir", lambda ed: wd)
    monkeypatch.setattr(orchestrator, "_restore_content", lambda *a, **k: None)
    monkeypatch.setattr(orchestrator, "_run_script", _fake_run)
    monkeypatch.setattr(orchestrator, "_carrega_catalogo", lambda url: (CATALOGO, ""))
    with pytest.raises(RuntimeError):
        orchestrator.run_stage("2026-12-22", "generate", {})
    assert lido["ligado"] is True and lido["catalogo"] == CATALOGO


# ======================================================== do generate ao HTML
def test_render_le_o_bloco_do_json_da_edicao(tmp_path, monkeypatch):
    import render_newsletter as rn
    f = gc.escolhe_fechamento(_fech(), _prov("provador-virtual"), _pool(90))
    (tmp_path / "content").mkdir()
    (tmp_path / "content" / "e1.json").write_text(json.dumps(
        {"content": {"cabecalho": "c", "titulo_edicao": "t", "sumario": ["a"],
                     "manchete": {"headline": "h", "corpo": "c"}},
         "provenance": {"itens": [{"tema": "provador-virtual"}]}, "fechamento": f}),
        encoding="utf-8")
    for nome, valor in (("CONTENT", tmp_path / "content"), ("RENDERS", tmp_path / "renders"),
                        ("CONFIG", tmp_path / "config"), ("TEMPLATES", BROKER / "templates")):
        monkeypatch.setattr(rn, nome, valor)
    html = rn.render_woow("e1", image_url="https://img").read_text(encoding="utf-8")
    assert "Leia também na mK" in html and "utm_content=2026-12-22" in html
    assert '<meta name="woow:temas" content="provador-virtual">' in html


def test_regerar_com_bloco_desligado_apaga_o_link_anterior(tmp_path, monkeypatch):
    """Achado da revisão: sem isto, o link da geração anterior ficava no estado e
    `_links_recentes` o contava como usado sem ele ter ido ao ar."""
    _, st = _roda_generate(tmp_path, monkeypatch,
                           {"saiu": True, "url_base": "https://metakosmos.com.br/a"})
    _, st = _roda_generate(tmp_path, monkeypatch, None)
    assert st.get("fechamento") is None


def test_motivo_velho_sai_do_health_quando_o_bloco_sai(tmp_path, monkeypatch):
    _, st = _roda_generate(tmp_path, monkeypatch, {"saiu": True, "url_base": "https://a"},
                           health={"fechamento": "catalogo_inacessivel", "barrados": 1})
    assert "fechamento" not in st["health"] and st["health"]["barrados"] == 1


def test_catalogo_em_host_interno_nem_e_baixado(monkeypatch):
    monkeypatch.setattr(orchestrator, "_abre_catalogo",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("baixou")))
    assert orchestrator._carrega_catalogo("https://localhost/c.json") == \
        (None, "catalogo_url_recusada")


def test_redirecionamento_para_host_interno_e_recusado():
    h = orchestrator._SoRedirecionaParaCatalogoAceitavel()
    with pytest.raises(orchestrator.urllib.error.URLError):
        h.redirect_request(None, None, 302, "", {}, "http://169.254.169.254/x")


# ================================================== host que resolve para IP interno
# Achado da revisão de segurança: o filtro por nome deixava passar um domínio público cujo
# DNS aponta para 169.254.169.254 (metadata do Cloud Run) ou para a rede interna.
@pytest.fixture(autouse=True)
def _dns_publico(monkeypatch):
    """Nenhum teste deste arquivo vai ao DNS de verdade: todo host resolve para IP público,
    salvo quando o teste troca."""
    monkeypatch.setattr(orchestrator, "_resolve_host", lambda host: ["142.250.79.16"])


@pytest.mark.parametrize("ip", ["169.254.169.254", "10.0.0.7", "127.0.0.1", "::1",
                                "fd00::1", "0.0.0.0"])
def test_nome_publico_que_resolve_para_ip_interno_nem_e_baixado(monkeypatch, ip):
    monkeypatch.setattr(orchestrator, "_resolve_host", lambda host: ["142.250.79.16", ip])
    monkeypatch.setattr(orchestrator, "_abre_catalogo",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("baixou")))
    assert orchestrator._carrega_catalogo("https://catalogo.exemplo.com/c.json") == \
        (None, "catalogo_url_recusada")


def test_host_que_nao_resolve_e_inacessivel_nao_recusado(monkeypatch):
    def _falha(host):
        raise OSError("nxdomain")
    monkeypatch.setattr(orchestrator, "_resolve_host", _falha)
    assert orchestrator._carrega_catalogo("https://nao-existe.exemplo.com/c.json") == \
        (None, "catalogo_inacessivel")


def test_redirecionamento_para_nome_que_resolve_interno_e_recusado(monkeypatch):
    monkeypatch.setattr(orchestrator, "_resolve_host", lambda host: ["169.254.169.254"])
    h = orchestrator._SoRedirecionaParaCatalogoAceitavel()
    with pytest.raises(orchestrator.urllib.error.URLError):
        h.redirect_request(None, None, 302, "", {}, "https://parece-publico.exemplo.com/x")


@pytest.mark.parametrize("url", ["https://localhost./c.json",
                                 "https://metadata.google.internal./c.json"])
def test_ponto_final_no_host_nao_contorna_o_filtro(url):
    assert not orchestrator._url_de_catalogo_aceitavel(url)
