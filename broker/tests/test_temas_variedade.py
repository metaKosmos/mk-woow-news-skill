"""Temas e variedade por campanha (PROD-4409, pedido 1 do Patrick em 21/12/2026).

Em novembro, 16 dos 24 assuntos da Daily Drops foram robôs ou IA comprando. A trava de
repetição barra a mesma URL, não o mesmo tema. Daqui em diante cada matéria pontuada sai com
um tema da lista da campanha, e duas regras se aplicam NO CÓDIGO, depois da nota do modelo:

- tema que apareceu em `limite_aparicoes` ou mais das últimas `janela_edicoes` edições perde
  `penalidade` pontos;
- no máximo `max_por_edicao` notas do mesmo tema chegam ao Escritor, então no máximo isso
  sai na edição.

O modelo só escolhe o tema. Pedir a ele para aplicar o -15 seria pedir aritmética a quem não
a faz de forma confiável, e o relatório de temas não conseguiria provar que a regra rodou.

Cada teste de corte tem o vizinho que continua passando, e o bloco de retrocompat prende o
default: campanha sem temas roda exatamente como antes.
"""
import json
import pathlib
import sys

import pytest

BROKER = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BROKER))
sys.path.insert(0, str(BROKER / "pipeline"))

import generate_content as gc  # noqa: E402
import orchestrator  # noqa: E402
from state_manager import CAMPANHA_PADRAO, LocalStore, StateManager  # noqa: E402

TEMAS = [{"slug": "agentic-commerce", "descricao": "IA que compra pelo consumidor"},
         {"slug": "provador-virtual", "descricao": "provar roupa e produto por imagem"},
         {"slug": "video-ia", "descricao": "vídeo e criativo gerado por IA"}]
VARIEDADE = {"max_por_edicao": 2, "janela_edicoes": 7, "limite_aparicoes": 2,
             "penalidade": 15}


def _item(i, score, tema):
    return {"id": i, "title": f"T{i}", "score": score, "tema": tema,
            "link": f"https://ex{i}.com/m"}


def _hist(*temas_por_edicao):
    return [{"edition": f"2026-12-{10 + n:02d}", "date": f"2026-12-{10 + n:02d}",
             "temas": list(t)} for n, t in enumerate(temas_por_edicao)]


# ================================================================ o tema vem do modelo
def test_score_le_o_tema_da_lista_da_campanha(monkeypatch):
    monkeypatch.setattr(gc, "gemini_json", lambda *a, **k: [
        {"id": 0, "score": 80, "tema": "agentic-commerce"},
        {"id": 1, "score": 70, "tema": "video-ia"}])
    out = gc.score({"model_score": "m"}, "k", "p", [{"id": 0}, {"id": 1}],
                   temas=["agentic-commerce", "video-ia"])
    assert [(i["id"], i["tema"]) for i in out] == [(0, "agentic-commerce"), (1, "video-ia")]


def test_tema_fora_da_lista_vira_sem_tema(monkeypatch):
    """O modelo inventa slug parecido ("agentic_commerce", "IA comprando"). Aceitar faria o
    teto contar dois temas onde há um, e o relatório abriria uma linha por grafia."""
    monkeypatch.setattr(gc, "gemini_json", lambda *a, **k: [
        {"id": 0, "score": 80, "tema": "agentic_commerce"},
        {"id": 1, "score": 70, "tema": None},
        {"id": 2, "score": 60, "tema": " Agentic-Commerce "}])
    out = gc.score({"model_score": "m"}, "k", "p", [{"id": 0}, {"id": 1}, {"id": 2}],
                   temas=["agentic-commerce"])
    assert {i["id"]: i["tema"] for i in out} == {0: "", 1: "", 2: "agentic-commerce"}


def test_score_sem_temas_nao_acrescenta_o_campo(monkeypatch):
    """Retrocompat: sem lista de temas, o item sai do score com as mesmas chaves de antes."""
    monkeypatch.setattr(gc, "gemini_json", lambda *a, **k: [
        {"id": 0, "score": 80, "tema": "qualquer"}])
    out = gc.score({"model_score": "m"}, "k", "p", [{"id": 0}])
    assert "tema" not in out[0]


def test_secao_de_temas_lista_slug_e_descricao_e_pede_o_campo():
    txt = gc.secao_temas(TEMAS)
    for t in TEMAS:
        assert t["slug"] in txt and t["descricao"] in txt
    assert '"tema"' in txt


def test_secao_de_temas_vazia_sem_temas():
    assert gc.secao_temas([]) == ""


# ======================================================================== penalidade
def test_tema_repetido_na_janela_perde_a_penalidade():
    scored = [_item(0, 90, "agentic-commerce"), _item(1, 80, "video-ia")]
    hist = _hist(["agentic-commerce"], ["agentic-commerce", "video-ia"])
    pool, rel = gc.aplica_variedade(scored, ["agentic-commerce", "video-ia"], VARIEDADE,
                                    hist, 8)
    por_id = {i["id"]: i for i in pool}
    assert por_id[0]["score"] == 75 and por_id[0]["score_modelo"] == 90
    # vizinho: video-ia saiu em UMA edição, abaixo do limite de 2, e fica intacto
    assert por_id[1]["score"] == 80 and "score_modelo" not in por_id[1]
    # e a ordem do pool segue a nota ajustada, que é a que o Escritor lê
    assert [i["id"] for i in pool] == [1, 0]
    assert rel["penalizados"] == [{"id": 0, "tema": "agentic-commerce", "de": 90, "para": 75}]


def test_aparicao_conta_edicao_e_nao_nota():
    """Duas notas do mesmo tema numa edição contam UMA aparição. Contar notas faria o tema
    ser punido por ter saído uma vez só, em dobro."""
    scored = [_item(0, 90, "agentic-commerce")]
    hist = _hist(["agentic-commerce", "agentic-commerce"])
    pool, rel = gc.aplica_variedade(scored, ["agentic-commerce"], VARIEDADE, hist, 8)
    assert pool[0]["score"] == 90
    assert rel["aparicoes"] == {"agentic-commerce": 1}


def test_janela_so_olha_as_ultimas_n_edicoes():
    scored = [_item(0, 90, "agentic-commerce")]
    hist = _hist(["agentic-commerce"], ["agentic-commerce"], ["video-ia"], ["video-ia"])
    var = {**VARIEDADE, "janela_edicoes": 2}
    pool, _ = gc.aplica_variedade(scored, ["agentic-commerce", "video-ia"], var, hist, 8)
    assert pool[0]["score"] == 90


def test_nota_penalizada_nao_fica_negativa():
    scored = [_item(0, 5, "agentic-commerce")]
    hist = _hist(["agentic-commerce"], ["agentic-commerce"])
    pool, _ = gc.aplica_variedade(scored, ["agentic-commerce"], VARIEDADE, hist, 8)
    assert pool[0]["score"] == 0


def test_penalidade_zero_desliga_so_a_penalidade():
    scored = [_item(i, 90 - i, "agentic-commerce") for i in range(4)]
    hist = _hist(["agentic-commerce"], ["agentic-commerce"])
    pool, rel = gc.aplica_variedade(scored, ["agentic-commerce"],
                                    {**VARIEDADE, "penalidade": 0}, hist, 8)
    assert rel["penalizados"] == []
    assert len(pool) == 3  # o teto continua: 2 + o piso de 3 completado (ver abaixo)


# ============================================================================ teto
def test_teto_por_edicao_deixa_no_maximo_dois_do_mesmo_tema_no_pool():
    scored = ([_item(i, 95 - i, "agentic-commerce") for i in range(5)]
              + [_item(10 + i, 60 - i, "video-ia") for i in range(3)]
              + [_item(20, 50, "provador-virtual"), _item(21, 49, "")])
    pool, rel = gc.aplica_variedade(scored, ["agentic-commerce", "video-ia",
                                             "provador-virtual"], VARIEDADE, [], 8)
    temas = [i["tema"] for i in pool]
    assert temas.count("agentic-commerce") == 2
    assert temas.count("video-ia") == 2
    assert [i["id"] for i in pool] == [0, 1, 10, 11, 20, 21]
    assert {c["id"] for c in rel["cortados_pelo_teto"]} == {2, 3, 4, 12}
    assert rel["relaxada"] is False


def test_nota_sem_tema_nao_entra_no_teto():
    """Sem tema não é um tema: cinco notas que o modelo não classificou não disputam vaga
    entre si. O relatório as mostra como `sem tema`, que é onde alguém repara."""
    scored = [_item(i, 90 - i, "") for i in range(5)]
    pool, _ = gc.aplica_variedade(scored, ["agentic-commerce"], VARIEDADE, [], 8)
    assert len(pool) == 5


def test_pool_respeita_o_tamanho_do_escritor():
    scored = [_item(i, 90 - i, ["agentic-commerce", "video-ia", "provador-virtual", ""][i % 4])
              for i in range(20)]
    pool, _ = gc.aplica_variedade(scored, ["agentic-commerce", "video-ia",
                                           "provador-virtual"], VARIEDADE, [], 8)
    assert len(pool) == 8


def test_pauta_monotematica_completa_o_piso_e_avisa():
    """Dia em que só há notícia de um tema: o teto deixaria 2 itens e o generate morreria no
    piso de 3 blocos. Perder a edição é pior que uma edição com 3 do mesmo tema, então o
    pool completa até o piso e o relatório marca `relaxada`, que vai para o estado."""
    scored = [_item(i, 90 - i, "agentic-commerce") for i in range(6)]
    pool, rel = gc.aplica_variedade(scored, ["agentic-commerce"], VARIEDADE, [], 8)
    assert len(pool) == gc.MIN_BLOCOS
    assert rel["relaxada"] is True


def test_sem_temas_configurados_o_pool_e_o_de_antes():
    """O default É o comportamento de hoje: os 8 primeiros por nota, nada ajustado."""
    scored = [_item(i, 90 - i, "agentic-commerce") for i in range(10)]
    antes = [dict(i) for i in scored]
    pool, rel = gc.aplica_variedade(scored, [], VARIEDADE, _hist(["agentic-commerce"] * 3), 8)
    assert pool == antes[:8]
    assert rel is None


# ========================================================== arquivo do workdir
def test_editorial_cfg_ausente_ou_podre_e_vazio(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "CONFIG", tmp_path)
    assert gc.editorial_cfg() == {}
    (tmp_path / "editorial.json").write_text("{podre", encoding="utf-8")
    assert gc.editorial_cfg() == {}
    (tmp_path / "editorial.json").write_text('["lista"]', encoding="utf-8")
    assert gc.editorial_cfg() == {}
    (tmp_path / "editorial.json").write_text(json.dumps({"temas": TEMAS}), encoding="utf-8")
    assert gc.editorial_cfg()["temas"] == TEMAS


# ============================================================== procedência leva o tema
def test_procedencia_carrega_o_tema_do_item():
    pool = [_item(i, 90 - i, ["agentic-commerce", "video-ia", ""][i % 3]) for i in range(3)]
    c = {"cabecalho": "c", "titulo_edicao": "t", "sumario": ["a", "b", "c"]}
    for campo, sid in zip(gc.BLOCK_FIELDS, range(3)):
        c[campo] = {"headline": f"H{sid}", "source_id": sid,
                    "corpo": "<p><strong data-link>f</strong></p>"}
    _, prov = gc.apply_provenance(c, pool)
    assert [i["tema"] for i in prov["itens"]] == ["agentic-commerce", "video-ia", ""]


def test_procedencia_sem_tema_no_pool_tem_o_formato_de_antes():
    pool = [{"id": i, "title": f"T{i}", "link": f"https://ex{i}.com/m"} for i in range(3)]
    c = {"cabecalho": "c", "titulo_edicao": "t", "sumario": ["a", "b", "c"]}
    for campo, sid in zip(gc.BLOCK_FIELDS, range(3)):
        c[campo] = {"headline": f"H{sid}", "source_id": sid,
                    "corpo": "<p><strong data-link>f</strong></p>"}
    _, prov = gc.apply_provenance(c, pool)
    assert all("tema" not in i for i in prov["itens"])


# =================================================================== lado do broker
def _local_sm(tmp_path, monkeypatch):
    sm = StateManager(LocalStore(tmp_path))
    monkeypatch.setattr(orchestrator, "_sm", lambda: sm)
    return sm


def _set(op, **kw):
    return orchestrator.set_curadoria({"op": op, "_email": "patrick@metakosmos.com.br", **kw})


def _regra(sm, slug=CAMPANHA_PADRAO):
    return orchestrator.get_curadoria(sm)["campanhas"][slug]


def test_operador_acrescenta_e_remove_tema(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set("temas", acao="add", slug="agentic-commerce", descricao="IA que compra")
    _set("temas", acao="add", slug="video-ia", descricao="vídeo por IA")
    temas = orchestrator._temas_da_campanha(_regra(sm))
    assert [t["slug"] for t in temas] == ["agentic-commerce", "video-ia"]
    assert temas[0]["por"] == "patrick@metakosmos.com.br" and temas[0]["em"]
    _set("temas", acao="remover", slug="agentic-commerce")
    assert [t["slug"] for t in orchestrator._temas_da_campanha(_regra(sm))] == ["video-ia"]


def test_add_de_tema_existente_atualiza_a_descricao(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set("temas", acao="add", slug="video-ia", descricao="velha")
    _set("temas", acao="add", slug="video-ia", descricao="nova")
    temas = orchestrator._temas_da_campanha(_regra(sm))
    assert [(t["slug"], t["descricao"]) for t in temas] == [("video-ia", "nova")]


@pytest.mark.parametrize("slug", ["Video IA", "video_ia", "", "x" * 41, "-video", 3])
def test_slug_de_tema_invalido_e_recusado(tmp_path, monkeypatch, slug):
    _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        _set("temas", acao="add", slug=slug, descricao="d")


def test_remover_tema_que_nao_existe_e_recusado(tmp_path, monkeypatch):
    _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida) as e:
        _set("temas", acao="remover", slug="video-ia")
    assert "video-ia" in str(e.value)


def test_tema_precisa_de_descricao(tmp_path, monkeypatch):
    """A descrição é o que o modelo lê para escolher. Slug sozinho ("midia-de-varejo")
    deixa o modelo adivinhar a fronteira entre dois temas vizinhos."""
    _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        _set("temas", acao="add", slug="video-ia", descricao="  ")


def test_teto_de_quantidade_de_temas(tmp_path, monkeypatch):
    _local_sm(tmp_path, monkeypatch)
    for i in range(orchestrator.TEMAS_MAX):
        _set("temas", acao="add", slug=f"tema-{i}", descricao="d")
    with pytest.raises(orchestrator.EntradaInvalida):
        _set("temas", acao="add", slug="um-a-mais", descricao="d")


def test_variedade_grava_so_o_que_veio(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    assert orchestrator._variedade_da_campanha(_regra(sm)) == orchestrator.VARIEDADE_PADRAO
    _set("variedade", max_por_edicao=1)
    v = orchestrator._variedade_da_campanha(_regra(sm))
    assert v == {**orchestrator.VARIEDADE_PADRAO, "max_por_edicao": 1}


@pytest.mark.parametrize("campo,valor", [("max_por_edicao", 0), ("max_por_edicao", 6),
                                         ("janela_edicoes", -1), ("janela_edicoes", 61),
                                         ("limite_aparicoes", 0), ("penalidade", 51),
                                         ("penalidade", 7.5), ("penalidade", "muito")])
def test_variedade_fora_de_faixa_e_recusada(tmp_path, monkeypatch, campo, valor):
    _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        _set("variedade", **{campo: valor})


def test_variedade_sem_campo_nenhum_e_recusada(tmp_path, monkeypatch):
    _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        _set("variedade")


def _envia(sm, edition, itens, date=None):
    sm.upsert_edition(edition, {"stage": "sent", "date": date or edition,
                                "provenance": {"publicados": len(itens), "itens": itens}})


def _it(n, tema=None):
    d = {"campo": gc.BLOCK_FIELDS[n % 5], "link": f"https://ex.com/{n}", "source": "F",
         "titulo_fonte": f"T{n}"}
    if tema is not None:
        d["tema"] = tema
    return d


def test_indice_de_publicados_guarda_o_tema(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _envia(sm, "2026-12-10", [_it(0, "video-ia"), _it(1)])
    links = sm.get_publicados(CAMPANHA_PADRAO)["links"]
    assert {l["link"]: l["tema"] for l in links} == {"https://ex.com/0": "video-ia",
                                                     "https://ex.com/1": ""}


def test_historico_de_temas_pega_as_ultimas_edicoes_antes_desta(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _envia(sm, "2026-12-10", [_it(0, "video-ia"), _it(1, "agentic-commerce")])
    _envia(sm, "2026-12-11", [_it(2)])  # edição antiga, sem tema: conta, sem tema nenhum
    _envia(sm, "2026-12-12", [_it(3, "agentic-commerce")])
    _envia(sm, "2026-12-14", [_it(4, "provador-virtual")])  # depois: não entra
    hist = orchestrator._historico_temas(sm, CAMPANHA_PADRAO, "2026-12-13", 2)
    assert hist == [{"edition": "2026-12-11", "date": "2026-12-11", "temas": [""]},
                    {"edition": "2026-12-12", "date": "2026-12-12",
                     "temas": ["agentic-commerce"]}]


def test_editorial_da_edicao_monta_o_arquivo_do_workdir(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set("temas", acao="add", slug="video-ia", descricao="vídeo por IA")
    _envia(sm, "2026-12-10", [_it(0, "video-ia")])
    ed = orchestrator._editorial_da_edicao("2026-12-11", sm)
    assert ed["campanha"] == CAMPANHA_PADRAO
    assert [t["slug"] for t in ed["temas"]] == ["video-ia"]
    assert ed["variedade"] == orchestrator.VARIEDADE_PADRAO
    assert ed["historico_temas"][0]["temas"] == ["video-ia"]


def test_editorial_da_edicao_nunca_levanta(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)

    def _boom(*a, **k):
        raise RuntimeError("GCS fora")
    monkeypatch.setattr(sm, "get_state", _boom)
    assert orchestrator._editorial_da_edicao("2026-12-11", sm) == {}


def test_campanha_sem_temas_manda_lista_vazia(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    assert orchestrator._editorial_da_edicao("2026-12-11", sm)["temas"] == []


def test_temas_de_uma_campanha_nao_vazam_para_outra(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set("criar", campanha="woow-beauty")
    _set("temas", acao="add", slug="video-ia", descricao="d", campanha="woow-beauty")
    assert orchestrator._temas_da_campanha(_regra(sm)) == []
    assert len(orchestrator._temas_da_campanha(_regra(sm, "woow-beauty"))) == 1


# ===================================================================== relatório
def test_relatorio_conta_temas_por_semana_com_percentual(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    # semana de 07/12 (seg) a 13/12
    _envia(sm, "2026-12-08", [_it(0, "agentic-commerce"), _it(1, "agentic-commerce"),
                              _it(2, "video-ia"), _it(3)])
    # semana de 14/12 a 20/12
    _envia(sm, "2026-12-15", [_it(4, "video-ia"), _it(5, "provador-virtual")])
    r = orchestrator.get_temas_report({"semanas": "4", "hoje": "2026-12-20"}, sm)
    sem = {s["inicio"]: s for s in r["semanas"]}
    s1 = sem["2026-12-07"]
    assert s1["notas"] == 4 and s1["edicoes"] == 1
    assert s1["temas"]["agentic-commerce"] == {"notas": 2, "pct": 50.0}
    assert s1["temas"]["sem tema"] == {"notas": 1, "pct": 25.0}
    assert s1["acima_do_limite"] == ["agentic-commerce"]
    s2 = sem["2026-12-14"]
    assert s2["temas"]["video-ia"]["pct"] == 50.0
    assert r["limite_pct"] == 30


def test_relatorio_sem_temas_gravados_nao_acusa_sem_tema(tmp_path, monkeypatch):
    """`sem tema` é ausência de dado, não um tema. Acusá-lo acima de 30% faria toda semana
    anterior ao deploy parecer falha da variedade."""
    sm = _local_sm(tmp_path, monkeypatch)
    _envia(sm, "2026-12-08", [_it(0), _it(1)])
    r = orchestrator.get_temas_report({"hoje": "2026-12-13"}, sm)
    assert r["semanas"][-1]["acima_do_limite"] == []


def test_relatorio_recorta_pelas_semanas_pedidas(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _envia(sm, "2026-11-02", [_it(0, "video-ia")])
    _envia(sm, "2026-12-15", [_it(1, "video-ia")])
    r = orchestrator.get_temas_report({"semanas": "2", "hoje": "2026-12-20"}, sm)
    assert [s["inicio"] for s in r["semanas"]] == ["2026-12-07", "2026-12-14"]


def test_relatorio_recusa_hoje_invalido(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        orchestrator.get_temas_report({"hoje": "ontem"}, sm)


@pytest.mark.parametrize("semanas", ["0", "-1", "abc", "53"])
def test_relatorio_recusa_semanas_invalidas(tmp_path, monkeypatch, semanas):
    sm = _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        orchestrator.get_temas_report({"semanas": semanas}, sm)


def test_relatorio_de_campanha_inexistente_e_recusado(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    with pytest.raises(orchestrator.EntradaInvalida):
        orchestrator.get_temas_report({"campanha": "daily-drop"}, sm)


def test_status_da_campanha_mostra_temas_e_variedade(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set("temas", acao="add", slug="video-ia", descricao="vídeo por IA")
    st = orchestrator.get_campanha_status({}, sm)
    assert [t["slug"] for t in st["temas"]] == ["video-ia"]
    assert st["variedade"] == orchestrator.VARIEDADE_PADRAO


# ================================================================ HTML com a marca
def test_html_publicado_carrega_os_temas_para_a_auditoria(monkeypatch):
    """O `auditar-temas.sh` lê o bucket público, como o `auditar-repeticao.sh`, sem login.
    O tema só chega lá se estiver no HTML."""
    import render_newsletter as rn
    monkeypatch.setattr(rn, "TEMPLATES", BROKER / "templates")
    tpl = rn.jinja_env().get_template(rn.TEMPLATE_DEFAULT)
    html = tpl.render(content={"manchete": {"headline": "h", "corpo": "c"}, "sumario": []},
                      temas=["agentic-commerce", "", "video-ia"], unsubscribe_url="u")
    assert '<meta name="woow:temas" content="agentic-commerce,,video-ia">' in html


def test_html_sem_temas_nao_tem_a_marca(monkeypatch):
    import render_newsletter as rn
    monkeypatch.setattr(rn, "TEMPLATES", BROKER / "templates")
    tpl = rn.jinja_env().get_template(rn.TEMPLATE_DEFAULT)
    html = tpl.render(content={"manchete": {"headline": "h", "corpo": "c"}, "sumario": []},
                      unsubscribe_url="u")
    assert "woow:temas" not in html


def test_workdir_leva_o_editorial_json(tmp_path, monkeypatch):
    sm = _local_sm(tmp_path, monkeypatch)
    _set("temas", acao="add", slug="video-ia", descricao="vídeo por IA")
    monkeypatch.setattr(orchestrator.secrets_store, "get_zma_gemini_env", lambda: {"K": "v"})
    wd = orchestrator._workdir("2026-12-11")
    try:
        doc = json.loads((wd / "config" / "editorial.json").read_text(encoding="utf-8"))
        assert [t["slug"] for t in doc["temas"]] == ["video-ia"]
    finally:
        import shutil; shutil.rmtree(wd, ignore_errors=True)


def test_generate_de_ponta_a_ponta_com_temas(tmp_path, monkeypatch):
    """O main do generate lê o editorial.json, manda os temas ao score, aplica o teto e grava
    o tema na procedência e o resumo em `editorial`. Gemini e rede são trocados."""
    base = tmp_path
    (base / "config" / "prompts").mkdir(parents=True)
    (base / "content").mkdir()
    for f in (BROKER / "config").glob("*.yaml"):
        (base / "config" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    for f in (BROKER / "config" / "prompts").glob("*.md"):
        (base / "config" / "prompts" / f.name).write_text(f.read_text(encoding="utf-8"),
                                                          encoding="utf-8")
    (base / ".envmk").write_text("GEMINI_API_NEWSLETTER_KEY=k\n", encoding="utf-8")
    (base / "config" / "editorial.json").write_text(json.dumps(
        {"temas": TEMAS, "variedade": VARIEDADE,
         "historico_temas": _hist(["agentic-commerce"], ["agentic-commerce"])}),
        encoding="utf-8")
    cands = [{"title": f"T{i}", "content": "c", "link": f"https://ex{i}.com/m",
              "source": "F"} for i in range(8)]
    (base / "content" / "e1.research.json").write_text(json.dumps(cands), encoding="utf-8")
    for nome, valor in (("BASE", base), ("CONFIG", base / "config"),
                        ("PROMPTS", base / "config" / "prompts"), ("CONTENT", base / "content")):
        monkeypatch.setattr(gc, nome, valor)
    temas_do_modelo = ["agentic-commerce"] * 5 + ["video-ia", "provador-virtual", ""]
    prompts = {}

    def _fake(cfg, key, model, system_prompt, user_data, expect, **kw):
        if user_data.startswith("Notícias para classificar"):
            return list(range(8))
        if user_data.startswith("Notícias para avaliar"):
            prompts["score"] = system_prompt
            return [{"id": i, "score": 90 - i, "tema": temas_do_modelo[i]} for i in range(8)]
        pool = json.loads(user_data.split("(JSON):\n", 1)[1])
        prompts["pool"] = pool
        c = {"cabecalho": "c", "titulo_edicao": "t",
             "sumario": [f"s{i}" for i in range(min(5, len(pool)))]}
        for campo, it in zip(gc.BLOCK_FIELDS, pool):
            c[campo] = {"headline": f"H{it['id']}", "source_id": it["id"],
                        "corpo": "<p><strong data-link>f</strong></p>"}
        return c

    monkeypatch.setattr(gc, "gemini_json", _fake)
    monkeypatch.setattr(sys, "argv", ["gc", "--edition", "e1", "--skip-link-check"])
    gc.main()
    out = json.loads((base / "content" / "e1.json").read_text(encoding="utf-8"))
    assert "agentic-commerce" in prompts["score"] and '"tema"' in prompts["score"]
    temas_pool = [i["tema"] for i in prompts["pool"]]
    assert temas_pool.count("agentic-commerce") == 2
    temas_pub = [i["tema"] for i in out["provenance"]["itens"]]
    assert temas_pub.count("agentic-commerce") <= 2
    assert out["editorial"]["temas"] == [t["slug"] for t in TEMAS]
    assert out["editorial"]["penalizados"]  # agentic-commerce saiu nas 2 últimas


def test_generate_sem_editorial_grava_editorial_none(tmp_path, monkeypatch):
    """Sem o arquivo, o generate roda como antes: nenhum tema no prompt, nada no estado."""
    base = tmp_path
    (base / "config" / "prompts").mkdir(parents=True)
    (base / "content").mkdir()
    for f in (BROKER / "config").glob("*.yaml"):
        (base / "config" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    for f in (BROKER / "config" / "prompts").glob("*.md"):
        (base / "config" / "prompts" / f.name).write_text(f.read_text(encoding="utf-8"),
                                                          encoding="utf-8")
    (base / ".envmk").write_text("GEMINI_API_NEWSLETTER_KEY=k\n", encoding="utf-8")
    cands = [{"title": f"T{i}", "content": "c", "link": f"https://ex{i}.com/m",
              "source": "F"} for i in range(5)]
    (base / "content" / "e1.research.json").write_text(json.dumps(cands), encoding="utf-8")
    for nome, valor in (("BASE", base), ("CONFIG", base / "config"),
                        ("PROMPTS", base / "config" / "prompts"), ("CONTENT", base / "content")):
        monkeypatch.setattr(gc, nome, valor)
    prompts = {}

    def _fake(cfg, key, model, system_prompt, user_data, expect, **kw):
        if user_data.startswith("Notícias para classificar"):
            return list(range(5))
        if user_data.startswith("Notícias para avaliar"):
            prompts["score"] = system_prompt
            return [{"id": i, "score": 90 - i} for i in range(5)]
        c = {"cabecalho": "c", "titulo_edicao": "t", "sumario": [f"s{i}" for i in range(5)]}
        for campo, sid in zip(gc.BLOCK_FIELDS, range(5)):
            c[campo] = {"headline": f"H{sid}", "source_id": sid,
                        "corpo": "<p><strong data-link>f</strong></p>"}
        return c

    monkeypatch.setattr(gc, "gemini_json", _fake)
    monkeypatch.setattr(sys, "argv", ["gc", "--edition", "e1", "--skip-link-check"])
    gc.main()
    out = json.loads((base / "content" / "e1.json").read_text(encoding="utf-8"))
    assert prompts["score"] == (BROKER / "config" / "prompts" / "score.md").read_text(
        encoding="utf-8")
    assert out["editorial"] is None
    assert all("tema" not in i for i in out["provenance"]["itens"])
