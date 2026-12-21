"""orchestrator.py — cola os estágios do pipeline com state/cost, server-side.

Materializa um workdir temporário (config/prompts/templates + content da edição vindo
do GCS), injeta os segredos como .envmk equivalente, roda os scripts portados via
subprocess, e persiste state + custo + publica HTML/imagem no bucket público.
"""
import copy
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import yaml

# `_SLUG_RE` vem de lá em vez de ser recompilado aqui: eram duas cópias do mesmo padrão em
# dois arquivos, e o aperto da v1.8.0 (fullmatch, sem hífen final) precisava ser aplicado nas
# duas para valer. A camada de baixo não importa esta, então a direção da dependência segue
# a mesma.
from state_manager import (StateManager, GcsStore, BRT, CAMPANHA_PADRAO, STAGE_RANK,
                           campanha_da_edicao, data_da_edicao, edition_id, split_edition_id,
                           _SLUG_RE)
from cost_tracker import compute_cost
import zma_metrics
import secrets_store
import notify

class EntradaInvalida(ValueError):
    """Entrada do operador que não passa na validação (URL sem esquema, campo faltando).

    Tipo próprio porque `json.JSONDecodeError` É subclasse de ValueError: mapear ValueError
    cru para 400 fazia estado corrompido (settings.json, schedule.json) se disfarçar de erro
    de digitação, com a mensagem do parser no lugar do alerta de corrupção."""


class EnvioBarradoPelaRevisao(RuntimeError):
    """O ZMA recusou o envio pela revisão (6608, 6609, 6611): a edição está pronta e só sai
    quando alguém libera no painel. Tipo próprio porque o tick trata diferente de falha: avisa
    quem libera e tenta de novo até o prazo, sem gastar o teto de tentativas do dia."""


BROKER_DIR = Path(__file__).resolve().parent
PIPELINE = BROKER_DIR / "pipeline"
CONFIG = BROKER_DIR / "config"
PUBLIC_BUCKET = os.environ.get("PUBLIC_BUCKET", "mk-woow-news-public")

# Agendamento (schedule.json no GCS, mesmo padrão de settings.json). weekdays: 0=seg..6=dom
# (datetime.weekday()). Default desligado e em modo revisão (auto_send=False -> não dispara).
SCHEDULE_DEFAULTS = {
    "enabled": False,
    "send_time": "10:00",          # HH:MM em BRT
    "weekdays": [0, 1, 2, 3, 4, 5, 6],
    "auto_send": False,
    "until": None,                 # "YYYY-MM-DD" opcional (janela, ex.: piloto de 7 dias)
    "prazo_envio": None,           # "HH:MM" BRT até quando o tick tenta; sem ele, send_time + 3h
    "last_run_date": None,
}
_SCHEDULE_SET_FIELDS = {"enabled", "send_time", "weekdays", "auto_send", "until", "prazo_envio"}
# Teto de tentativas por dia para falha comum (PROD-3167). Edição barrada pela revisão do ZMA
# não conta: ela tenta até o prazo.
TENTATIVAS_POR_DIA = 3
# Um blob por campanha, e não um documento único, pelo mesmo motivo que fez `clients/` virar
# um blob por pessoa: o `last_run_date` é um claim escrito no meio do tick, e documento único
# faz dois ticks de campanhas diferentes se sobrescreverem. A constante existe porque a
# string "schedule.json" estava literal em quatro pontos até a v1.7.0 — se um escapasse na
# migração, o claim gravaria onde ninguém lê e o tick rodaria a cada 15 min o dia inteiro.
SCHEDULE_PREFIX = "schedules/"
SCHEDULE_KEY_LEGADO = "schedule.json"


def _sm():
    return StateManager(GcsStore())


def _resolve_edition_date(edition, carimbo=None):
    """Data da edição (YYYY-MM-DD). Daily Drops: a chave já é a data; se não casar
    (legado wNN), usa o carimbo do pipeline e, sem ele, hoje em BRT.

    A CHAVE tem precedência sobre o carimbo, e isso não é preferência de estilo. O
    `edition_date` vem do `generate_content`, calculado no relógio do container, que roda em
    UTC: edição gerada depois das 21h BRT carimba o dia seguinte. A trava de repetição
    recorta a memória por esta data, então um dia a mais aqui faz a janela pular a véspera e
    devolve inteira a repetição de 1 dia, que é a esmagadora maioria dos casos medidos.
    Preferir a chave torna a classe toda de erro de fuso inalcançável para edição diária.

    O parse sai por `split_edition_id` (v1.8.0) e não mais por um fullmatch de data solto: o
    id composto `<slug>--<data>` também CARREGA a data, e o fullmatch antigo não casava com
    ele. Sem isto o defeito é silencioso e vale para TODA edição de campanha não-padrão — a
    função desceria para o carimbo (relógio UTC do container) ou para hoje-BRT, gravaria
    `date` errado, e o recorte de janela da trava de repetição, que compara
    `entrada.date < data_da_edicao`, corromperia a memória de publicados junto."""
    _campanha, data_do_id = split_edition_id(edition)
    if data_do_id:
        return data_do_id
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", (carimbo or "").strip()):
        return carimbo.strip()
    return datetime.now(BRT).strftime("%Y-%m-%d")


def _rates():
    return yaml.safe_load((CONFIG / "cost_rates.yaml").read_text(encoding="utf-8"))


def _delivery():
    """Seção delivery do newsletter.yaml (from_email/from_name/topic_id + lista fallback)."""
    return yaml.safe_load((CONFIG / "newsletter.yaml").read_text(encoding="utf-8"))["delivery"]


def _workdir(edition):
    """Cria workdir com config/, prompts, templates e content/ da edição (do GCS)."""
    d = Path(tempfile.mkdtemp(prefix=f"woow-{edition}-"))
    try:
        return _popula_workdir(d, edition)
    except Exception:
        # a partir daqui há leitura do GCS (fontes), que pode falhar. Sem isto o tempdir
        # ficava órfão: quem chamou ainda não recebeu `d` e o finally dele não limpa.
        shutil.rmtree(d, ignore_errors=True)
        raise


def _popula_workdir(d, edition):
    (d / "config" / "prompts").mkdir(parents=True)
    (d / "content").mkdir(); (d / "templates").mkdir(); (d / "renders").mkdir()
    for f in CONFIG.glob("*.yaml"):
        (d / "config" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    for f in (CONFIG / "prompts").glob("*.md"):
        (d / "config" / "prompts" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    # Campanha da edição, resolvida UMA vez: fontes, perfil editorial e memória saem dela.
    campanha = _campanha_da_edicao_id(edition)
    # Fontes: o estado mutável (sources.json no GCS) manda sobre o feeds.yaml do container, e
    # a seleção da campanha recorta o que sobra. Sem nada gravado dos dois lados,
    # _effective_feeds devolve o próprio seed — nada muda.
    _write_feeds_yaml(d / "config" / "feeds.yaml", _effective_feeds(campanha=campanha))
    # Perfil editorial da campanha, mesclado por chave contra uma lista fechada. Sem perfil,
    # o YAML do container fica byte a byte como está.
    _write_newsletter_yaml(d / "config" / "newsletter.yaml", campanha)
    # Memória do que já saiu, recortada pela campanha e pela janela DESTA edição. Mesmo
    # padrão do feeds.yaml acima: o research lê arquivo, nunca o GCS, e continua puro.
    _write_publicados_json(d / "config" / "publicados.json", _memoria_publicados(edition))
    # Temas e variedade da campanha (PROD-4409): o generate lê, como lê o publicados.json.
    (d / "config" / "editorial.json").write_text(
        json.dumps(_editorial_da_edicao(edition), ensure_ascii=False, indent=2),
        encoding="utf-8")
    for f in (BROKER_DIR / "templates").glob("*.j2"):
        (d / "templates" / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    env = secrets_store.get_zma_gemini_env()
    (d / ".envmk").write_text("\n".join(f"{k}={v}" for k, v in env.items()), encoding="utf-8")
    return d


def _run_script_proc(workdir, script, args):
    """Roda um script portado com BASE = workdir e devolve o processo, sem levantar. O envio
    precisa do código de saída E do stdout da recusa (campanha criada, código do ZMA), que o
    `_run_script` descarta."""
    dst = workdir / script
    dst.write_text((PIPELINE / script).read_text(encoding="utf-8"), encoding="utf-8")
    return subprocess.run([sys.executable, str(dst), *args], cwd=str(workdir),
                          capture_output=True, text=True, timeout=600)


def _run_script(workdir, script, args):
    """Roda um script portado com BASE = workdir (copia o script p/ lá p/ isolar paths)."""
    proc = _run_script_proc(workdir, script, args)
    if proc.returncode != 0:
        raise RuntimeError(f"{script} falhou: {proc.stderr[-800:]}")
    return proc.stdout


def _persist_content(sm, wd, edition):
    for f in (wd / "content").glob(f"{edition}*"):
        sm.store.write(f"content/{f.name}", f.read_text(encoding="utf-8"))


def _restore_content(sm, wd, edition):
    for suffix in (".research.json", ".research.md", ".json", ".md", ".usage.json"):
        raw = sm.store.read(f"content/{edition}{suffix}")
        if raw:
            (wd / "content" / f"{edition}{suffix}").write_text(raw, encoding="utf-8")


def _publish_key(edition):
    """Caminho do HTML público da edição. Existe para ser testável sem GCS: é o terceiro
    lugar onde duas campanhas colidiam no mesmo dia, e o id composto o separa sozinho."""
    return f"nl/{edition}.html"


def _publish_public(wd, edition):
    """Sobe HTML + imagem pro bucket público; devolve (html_url, img_url)."""
    from google.cloud import storage
    bucket = storage.Client().bucket(PUBLIC_BUCKET)
    html = wd / "renders" / f"woow-{edition}.html"
    bucket.blob(_publish_key(edition)).upload_from_filename(
        str(html), content_type="text/html; charset=utf-8")
    html_url = f"https://storage.googleapis.com/{PUBLIC_BUCKET}/{_publish_key(edition)}"
    img_url = ""
    for ext in ("jpg", "png"):
        img = wd / "renders" / f"woow-{edition}-manchete.{ext}"
        if img.exists():
            bucket.blob(f"nl/img/{img.name}").upload_from_filename(str(img))
            img_url = f"https://storage.googleapis.com/{PUBLIC_BUCKET}/nl/img/{img.name}"
            break
    return html_url, img_url


def _read_health(wd, edition):
    """Lê o health.json que a research.py grava no workdir (None se ausente/ilegível)."""
    p = wd / "content" / f"{edition}.research.health.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def _record_stage_error(sm, edition, stage, exc):
    """Persiste a falha do estágio em health.last_error (merge raso no health existente,
    p/ não apagar candidates/feed_errors da pesquisa)."""
    try:
        health = dict(sm.get_state(edition).get("health") or {})
        health["last_error"] = {"stage": stage, "message": str(exc)[:500],
                                "at": datetime.now(BRT).isoformat(timespec="seconds")}
        sm.upsert_edition(edition, {"health": health})
    except Exception as inner:  # noqa: BLE001 — registrar erro não pode mascarar o erro real
        print(f"[health] não registrei erro de {edition}/{stage}: {inner}")


def _clear_stage_error(sm, edition):
    """Limpa health.last_error após um estágio concluir OK (no-op se não houver)."""
    health = sm.get_state(edition).get("health")
    if health and "last_error" in health:
        sm.upsert_edition(edition, {"health": {k: v for k, v in health.items()
                                               if k != "last_error"}})


HTML_HISTORY_MAX = 20  # teto do histórico por edição (evita crescimento sem limite no estado)


def _write_render_html(wd, edition, html):
    """Escreve o HTML da edição em renders/ (de onde _publish_public/versioned leem)."""
    (wd / "renders" / f"woow-{edition}.html").write_text(html, encoding="utf-8")


def _publish_html_version(wd, edition, stamp):
    """Sobe uma cópia IMUTÁVEL do HTML atual em nl/hist/<ed>/<stamp>.html (histórico) e
    devolve a URL pública. Diferente do nl/<ed>.html (latest), este objeto nunca é
    sobrescrito — é o snapshot que o painel lista como versão."""
    from google.cloud import storage
    bucket = storage.Client().bucket(PUBLIC_BUCKET)
    key = f"nl/hist/{edition}/{stamp}.html"
    bucket.blob(key).upload_from_filename(
        str(wd / "renders" / f"woow-{edition}.html"), content_type="text/html; charset=utf-8")
    return f"https://storage.googleapis.com/{PUBLIC_BUCKET}/{key}"


def _append_html_history(sm, edition, url, source, by, stamp):
    """Anexa uma versão de HTML ao html_history da edição (merge lê-anexa-grava; o
    upsert_edition faz merge raso, então a lista inteira é reescrita). Cortada em
    HTML_HISTORY_MAX (mantém as mais recentes)."""
    hist = list(sm.get_state(edition).get("html_history") or [])
    hist.append({"url": url, "at": datetime.now(BRT).isoformat(timespec="seconds"),
                 "source": source, "by": by or "", "stamp": stamp})
    hist = hist[-HTML_HISTORY_MAX:]
    sm.upsert_edition(edition, {"html_history": hist})
    return hist


def _publish_edition_html(sm, wd, edition, source, by=""):
    """Publica o HTML de renders/woow-<ed>.html: atualiza o 'latest' estável (nl/<ed>.html,
    o que vai no envio) E grava um snapshot imutável versionado, registrando-o no
    html_history do estado (espelhado pro painel). Devolve (latest_url, img_url)."""
    html_url, img_url = _publish_public(wd, edition)     # latest estável + imagem
    # microssegundos no stamp: 2 publicações no mesmo segundo não colidem no path imutável
    stamp = datetime.now(BRT).strftime("%Y%m%dT%H%M%S%f")
    ver_url = _publish_html_version(wd, edition, stamp)   # snapshot imutável
    _append_html_history(sm, edition, ver_url, source, by, stamp)
    _descarta_campanha_desatualizada(sm, edition)
    return html_url, img_url


def _generate_manual_html(sm, wd, edition, payload):
    """Estágio 'generate' de campanhas manual_html: pula research/generate, recebe o HTML
    pronto (o CLI lê o arquivo local e manda o conteúdo no payload), publica no bucket
    público e marca 'ready'. `wd` já vem pronto (workdir do run_stage) — assinatura pensada
    para teste isolado (basta mockar _publish_public)."""
    payload = payload or {}
    html = payload.get("html")
    subject = payload.get("subject")
    preheader = payload.get("preheader", "")
    if not html or not subject:
        raise EntradaInvalida("manual_html exige 'html' (conteúdo) e 'subject' no payload")
    _write_render_html(wd, edition, html)
    html_url, _ = _publish_edition_html(sm, wd, edition, "manual_html", by=payload.get("_email", ""))
    # front-matter mínimo p/ o send_zma.py ler o subject (o corpo do .md é ignorado no send;
    # o conteúdo real do email é o HTML público via --content-url).
    fm = "---\n" + yaml.safe_dump({"subject": subject}, allow_unicode=True) + "---\n"
    (wd / "content" / f"{edition}.md").write_text(fm, encoding="utf-8")
    _persist_content(sm, wd, edition)
    patch = {"stage": "ready", "type": "manual_html", "subject": subject,
             "preheader": preheader, "preview_url": html_url,
             "date": _resolve_edition_date(edition)}
    if payload.get("list_key"):
        patch["list_key"] = payload["list_key"]  # lista por campanha (override no send)
    sm.upsert_edition(edition, patch)
    _clear_stage_error(sm, edition)
    return {"stage": "ready", "type": "manual_html", "preview_url": html_url, "subject": subject}


# Só a LISTA é par. `list_key` e `list_name` identificam o MESMO objeto no ZMA, e resolvê-los
# em níveis diferentes descreveria uma lista que não é a alvo.
#
# Remetente NÃO é par, e a diferença foi medida num ensaio antes de entregar: `from_name` é o
# nome exibido e é independente do endereço. "WooW! Beauty <news@metakosmos.com.br>" é
# exatamente o arranjo que a v1.8.0 recomenda enquanto o remetente verificado no ZMA for um
# só (erro 6610). Se o nome herdasse o nível do endereço, a campanha que define só o
# `from_name` — o caminho recomendado — teria a escolha ignorada em silêncio, e o e-mail
# sairia assinado "WooW! Daily Drops".
_ENTREGA_PARES = (("list_key", "list_name"),)
_ENTREGA_SOZINHOS = ("from_email", "from_name")


def resolve_entrega(sm, edition, st=None, campanha=None):
    """Alvo do envio na precedência da decisão 6, com a ORIGEM de cada campo.

    edição (`st.list_key`) > campanha > `settings.json` global > `newsletter.yaml` do
    container. O global vira fallback herdado: ninguém mais escreve nele.

    A origem vai junto e não é enfeite: com quatro níveis, "para qual lista isso foi?" deixa
    de ter resposta óbvia, e o operador que trocou a lista da campanha e viu o envio ir para
    outra não teria como distinguir defeito de herança.

    Chave e nome de lista são resolvidos como PAR, não campo a campo. Resolvidos em separado,
    a campanha podia definir `list_name` e o `settings` continuar mandando o `list_key` — e o
    `list_key` é quem manda no envio. O operador leria "lista: WooW Beauty" e a newsletter
    sairia para o time mK. O secundário pode vir de um nível MAIS GERAL que o principal
    (é o que preserva o comportamento de hoje, onde `active_list_name` vazio cai no nome do
    config), nunca de um mais específico."""
    st = st if st is not None else {}
    if campanha is None:
        campanha = _campanha_da_edicao_id(edition, sm, st)
    try:
        _slug, regra, _doc = _regra(sm, campanha)
    except Exception as exc:  # noqa: BLE001 — roda no send; não pode derrubar o envio
        print(f"[entrega] não li a campanha {campanha!r} ({exc}); herdando o global")
        regra = {}
    try:
        settings = json.loads(sm.store.read("settings.json") or "{}")
    except (ValueError, TypeError) as exc:
        print(f"[entrega] settings.json ilegível ({exc}); herdando o config")
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    deliv = _delivery()
    niveis = (
        ("edicao", {"list_key": st.get("list_key")}),
        ("campanha", _entrega_da_campanha(regra)),
        ("settings", {"list_key": settings.get("active_list_key"),
                      "list_name": settings.get("active_list_name"),
                      "from_email": settings.get("active_from_email"),
                      "from_name": settings.get("active_from_name")}),
        ("config", {"list_key": deliv.get("list_key"), "list_name": deliv.get("list_name"),
                    "from_email": deliv.get("from_email"), "from_name": deliv.get("from_name")}),
    )

    def _val(fonte, campo):
        v = (fonte or {}).get(campo)
        return v.strip() if isinstance(v, str) and v.strip() else ""

    out = {c: "" for c in _ENTREGA_CAMPOS}
    origem = {c: "ausente" for c in _ENTREGA_CAMPOS}
    for campo in _ENTREGA_SOZINHOS:
        for nivel, fonte in niveis:
            if _val(fonte, campo):
                out[campo], origem[campo] = _val(fonte, campo), nivel
                break
    for principal, secundario in _ENTREGA_PARES:
        for nivel, fonte in niveis:
            if not _val(fonte, principal):
                continue
            out[principal], origem[principal] = _val(fonte, principal), nivel
            # O secundário vem do MESMO nível ou de lugar nenhum. Herdá-lo de um nível mais
            # geral colava o nome de uma lista na chave de OUTRA: a campanha define
            # `list_key`, o nome cai para o do container, e a tela passa a anunciar a lista
            # errada ao lado da chave certa. Rótulo errado é pior que rótulo nenhum, e a tela
            # imprime "—" quando não há.
            if _val(fonte, secundario):
                out[secundario], origem[secundario] = _val(fonte, secundario), nivel
            break
    nome = (regra or {}).get("nome") or campanha
    if campanha != CAMPANHA_PADRAO:
        # Campanha não-default ganha nome próprio no painel do ZMA. O nome não é chave (as
        # métricas vão por `campaign_key`), mas é o que uma pessoa lê para saber qual das
        # newsletters ela está olhando.
        out["campaign_name"] = f"{nome} {data_da_edicao(edition, st)}"
    return {**out, "campanha": campanha, "origem": origem}


def _resultado_envio(stdout):
    """Resultado do send_zma.py: a última linha JSON do stdout, ou {} se não houver."""
    for linha in reversed((stdout or "").splitlines()):
        linha = linha.strip()
        if linha.startswith("{"):
            try:
                return json.loads(linha)
            except ValueError:
                return {}
    return {}


def _ultima_linha(texto):
    linhas = [l.strip() for l in (texto or "").splitlines() if l.strip()]
    return linhas[-1][:300] if linhas else ""


def _proximo_envio(envio, res, rc, agora, erro=""):
    """Próximo `envio_zma` da edição a partir do resultado do send_zma.py. Função pura.

    A recusa da revisão abre o modo barrado, e dentro dele qualquer recusa o mantém: com a
    revisão aberta no painel o ZMA responde outros códigos (6605, status mudou), e tratá-los
    como falha comum trocaria o prazo pelo teto de 3 tentativas do dia. Falha sem resposta do
    ZMA (token, rede) também mantém, mas fica em `ultimo_erro`, para o aviso do prazo não a
    apresentar como revisão.

    `criada_em` marca a campanha nova, e é por ele que o aviso diz qual liberar quando há duas
    com o mesmo nome no painel. `ja_tinha_saido` marca a edição que não saiu por esta
    tentativa: outra campanha com o mesmo nome já constava como enviada."""
    envio = envio or {}
    novo = dict(envio)
    tipo = res.get("tipo")
    chave = res.get("campaign_key")
    for campo in ("campaign_key", "campaign_id", "campaign_name"):
        if res.get(campo):
            novo[campo] = res[campo]
    if chave and chave != envio.get("campaign_key") and tipo != "ja_enviada":
        novo["criada_em"] = agora
    if rc == 0 and tipo in ("enviada", "ja_enviada"):
        novo["status"] = "enviada"
        novo["enviada_em"] = res.get("enviada_em") or agora
        if tipo == "ja_enviada" and chave != envio.get("campaign_key"):
            novo["ja_tinha_saido"] = True
        return novo
    if res.get("code"):
        novo["codigo"] = res["code"]
        novo["significado"] = res.get("significado") or ""
    if tipo == "revisao" or envio.get("status") in ("barrado_revisao", "prazo_vencido"):
        novo["status"] = "barrado_revisao"
        novo.setdefault("barrado_em", agora)
        novo["tentativas_envio"] = envio.get("tentativas_envio", 0) + 1
        novo["ultima_tentativa_em"] = agora
        if res.get("code"):
            novo.pop("ultimo_erro", None)
        else:
            novo["ultimo_erro"] = (res.get("erro") or _ultima_linha(erro)
                                   or "sem resposta legível do Zoho")
    elif novo.get("campaign_key"):
        novo["status"] = "erro"
    return novo


def _descarta_campanha_desatualizada(sm, edition):
    """Conteúdo novo tira de uso a campanha que o ZMA criou com o antigo: o ZMA importa HTML e
    assunto na criação, e reenviar aquela campanha mandaria a versão velha. A chave sai do
    `envio_zma` para `descartadas`, a tentativa seguinte cria outra, e os avisos zeram para o
    aviso novo citar a campanha nova. O modo barrado fica, e o prazo com ele."""
    envio = sm.get_state(edition).get("envio_zma") or {}
    if not envio.get("campaign_key") or envio.get("status") == "enviada":
        return
    novo = {k: v for k, v in envio.items()
            if k not in ("campaign_key", "campaign_id", "criada_em", "avisos")}
    novo["descartadas"] = list(envio.get("descartadas") or []) + [
        {"campaign_key": envio["campaign_key"], "criada_em": envio.get("criada_em") or ""}]
    sm.upsert_edition(edition, {"envio_zma": novo})


def _build_send_args(edition, st, deliv, sender, active_list, entrega=None):
    """Monta os args do send_zma.py (função pura, testável).

    `entrega` é o resultado de `resolve_entrega` (v1.8.0) e, quando vem, manda em lista e
    remetente: ele já aplicou a precedência inteira, a edição inclusive. Parâmetro NOVO com
    default no fim, e não posicional no meio, porque os sete testes de `test_send_args.py`
    chamam esta função com cinco posicionais e são o gabarito do comportamento de antes —
    mesma disciplina que a v1.7.0 aplicou ao `build_health`.

    O `--campaign-name` tem três caminhos e nenhum deles é acidental: `manual_html` mantém o
    dela, campanha não-default ganha o próprio, e o Daily Drops NÃO manda o arg — quem monta
    o nome dele é o `send_zma` (`mK Newsletter <stem>`), e mandá-lo aqui renomearia o
    histórico de quem lê o painel do ZMA."""
    entrega = entrega or {}
    args = [f"content/{edition}.md", "--content-url", st.get("preview_url"), "--send",
            "--from-email", entrega.get("from_email") or sender["from_email"],
            "--from-name", entrega.get("from_name") or sender["from_name"],
            "--topic-id", str(deliv["topic_id"])]
    if st.get("type") == "manual_html":
        args += ["--campaign-name", st.get("campaign_name") or f"mK Campanha {edition}"]
    elif entrega.get("campaign_name"):
        args += ["--campaign-name", entrega["campaign_name"]]
    list_key = st.get("list_key") or entrega.get("list_key") or (active_list or {}).get("list_key")
    list_name = entrega.get("list_name") or (active_list or {}).get("list_name")
    if list_key:
        args += ["--list-key", list_key]
    elif list_name:
        args += ["--list-name", list_name]
    return args


def run_stage(edition, stage, payload):
    # A régua do id vale em TODA porta que escreve estado com ele, não só na criação. O
    # `_persist_content` logo abaixo usa a string como PADRÃO DE GLOB, e `nl/hist/<id>/` a usa
    # como segmento de path: um `--edition "e*"` ou `--edition a/b` chegando por aqui produz
    # exatamente os modos de falha que a guarda documenta, e /run é a rota mais usada de todas.
    edition = _valida_edition_id(edition)
    sm = _sm()
    wd = None
    try:
        # _workdir lê estado do GCS (fontes), então pode falhar: fica DENTRO do try para a
        # falha virar health.last_error em vez de sumir. Um send em 'ready' não tem nada a
        # ver com feeds, mas morria calado se a leitura de sources.json quebrasse.
        wd = _workdir(edition)
        _restore_content(sm, wd, edition)

        if stage == "research":
            out = _run_script(wd, "research.py", ["--edition", edition])
            print(f"[research {edition}]\n{out.strip()}")
            _persist_content(sm, wd, edition)
            patch = {"stage": "researched", "date": _resolve_edition_date(edition)}
            health = _read_health(wd, edition)
            if health is not None:
                patch["health"] = health  # pesquisa OK -> health nova, sem last_error
            sm.upsert_edition(edition, patch)
            summary = (wd / "content" / f"{edition}.research.md").read_text(encoding="utf-8")[:4000]
            h = health or {}
            # Fora do summary de propósito: ele é cortado em 4000 caracteres, e o dia com
            # muitos barrados é justamente o dia em que o corte comeria o que interessa.
            return {"stage": "researched", "summary": summary, "log": out.strip(),
                    "campanha": campanha_da_edicao(sm.get_state(edition), edition),
                    "barrados": h.get("barrados"),
                    "barrados_itens": h.get("barrados_itens") or [],
                    "parecidos": h.get("parecidos"), "alerta": h.get("alerta")}

        if stage == "generate":
            etype = sm.get_state(edition).get("type", "news_auto")
            if etype == "manual_html":
                return _generate_manual_html(sm, wd, edition, payload)
            # O stdout do pipeline vai para o log do Cloud Run. Sem isto ele era capturado
            # e descartado, e os números que explicam a edição ("Candidatos: 72", "No
            # território: N", "enviados ao Escritor: N", cada DESCARTADO) não existiam em
            # lugar nenhum: em 02/09 não deu para saber quantos itens o Escritor recebeu no
            # dia em que ele inventou uma notícia.
            # O catálogo do bloco de fechamento só é baixado aqui, e não no _workdir, que
            # roda em todo estágio: um envio não pode depender do catálogo estar no ar.
            _escreve_fechamento(wd, edition, sm)
            print(f"[generate {edition}]\n{_run_script(wd, 'generate_content.py', ['--edition', edition]).strip()}")
            _run_script(wd, "generate_image.py", ["--edition", edition])
            img_ext = next((e for e in ("jpg", "png")
                            if (wd / "renders" / f"woow-{edition}-manchete.{e}").exists()), None)
            render_args = ["--edition", edition]
            if img_ext:
                render_args += ["--image-url",
                                f"https://storage.googleapis.com/{PUBLIC_BUCKET}/nl/img/woow-{edition}-manchete.{img_ext}"]
            _run_script(wd, "render_newsletter.py", render_args)
            usage = json.loads((wd / "content" / f"{edition}.usage.json").read_text(encoding="utf-8"))
            cost = compute_cost(usage, _rates())
            gerado = json.loads((wd / "content" / f"{edition}.json").read_text(encoding="utf-8"))
            meta = gerado.get("meta", {})
            # Procedência de cada link publicado (MAR-483). Vai para o estado porque é no
            # painel e no `queue` que alguém repara em item descartado ou link suspeito.
            prov = gerado.get("provenance") or {}
            html_url, img_url = _publish_edition_html(sm, wd, edition, "news_auto")
            _persist_content(sm, wd, edition)
            # Sempre gravado, inclusive None: regerar com o bloco desligado tem de apagar o
            # link da geração anterior, senão `_links_recentes` o conta como usado sem ele ter
            # ido ao ar. Bloco ligado que não saiu fica no health, onde o painel olha (merge
            # raso, como o _record_stage_error, para não apagar o que a pesquisa gravou); o
            # motivo velho sai quando o bloco sai ou é desligado.
            fechamento = gerado.get("fechamento")
            extra = {"fechamento": fechamento}
            health = dict(sm.get_state(edition).get("health") or {})
            if fechamento is not None and not fechamento.get("saiu"):
                health["fechamento"] = fechamento.get("motivo")
                extra["health"] = health
            elif "fechamento" in health:
                health.pop("fechamento")
                extra["health"] = health
            sm.upsert_edition(edition, {**extra, "stage": "ready", "subject": meta.get("subject", ""),
                                        "image_ready": True, "tokens": usage, "cost": cost,
                                        "preview_url": html_url,
                                        "provenance": prov,
                                        # temas e variedade em vigor nesta edição; None
                                        # quando a campanha não tem temas
                                        "editorial": gerado.get("editorial"),
                                        "link_check": gerado.get("link_check"),
                                        "date": _resolve_edition_date(edition,
                                                                     meta.get("edition_date"))})
            _clear_stage_error(sm, edition)
            return {"stage": "ready", "preview_url": html_url, "image_url": img_url,
                    "subject": meta.get("subject", ""), "cost_brl": round(cost["total_brl"], 4),
                    "itens": prov.get("publicados"),
                    "descartados": [d.get("motivo") for d in prov.get("descartados") or []],
                    "links_suspeitos": (gerado.get("link_check") or {}).get("suspeitos") or [],
                    "fechamento": gerado.get("fechamento")}

        if stage == "send":
            st = sm.get_state(edition)
            entrega = resolve_entrega(sm, edition, st)
            send_args = _build_send_args(edition, st, _delivery(),
                                         get_active_sender(sm), get_active_list(sm), entrega)
            anterior = st.get("envio_zma") or {}
            if anterior.get("campaign_key"):
                # Nova tentativa (barrada pela revisão, ou falha depois de criar): reenvia a
                # MESMA campanha. Criar outra deixaria duas no painel, e quem libera uma
                # enquanto o broker manda a outra faz a lista inteira receber duas vezes.
                send_args += ["--campaign-key", anterior["campaign_key"]]
                if anterior.get("campaign_id"):
                    send_args += ["--campaign-id", anterior["campaign_id"]]
            try:
                proc = _run_script_proc(wd, "send_zma.py", send_args)
                saida, rc, falha = proc.stdout, proc.returncode, proc.stderr
            except subprocess.TimeoutExpired as e:
                # O que o script imprimiu antes do teto vale: a chave da campanha já criada
                # está ali, e sem ela a tentativa seguinte criaria outra.
                saida = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) \
                    else (e.stdout or "")
                rc, falha = None, f"send_zma.py estourou o teto de {e.timeout:.0f} s"
            res = _resultado_envio(saida)
            envio = _proximo_envio(anterior, res, rc,
                                   datetime.now(BRT).isoformat(timespec="seconds"), falha)
            if envio.get("status") != "enviada":
                if envio:
                    sm.upsert_edition(edition, {"envio_zma": envio})
                if envio.get("status") == "barrado_revisao":
                    raise EnvioBarradoPelaRevisao(f"send_zma.py: {falha[-800:]}")
                raise RuntimeError(f"send_zma.py falhou: {falha[-800:]}")
            # A chave é a da campanha que SAIU: liberada como cópia no painel, é a da cópia, e
            # é por ela que as métricas leem o relatório.
            key = envio.get("campaign_key", "")
            sm.upsert_edition(edition, {"stage": "sent", "campaign_key": key, "envio_zma": envio})
            _clear_stage_error(sm, edition)
            # `alvo` no retorno: com quatro níveis de precedência, o operador precisa poder
            # ler PARA ONDE foi e DE ONDE veio o alvo, sem abrir o painel do ZMA.
            return {"stage": "sent", "campaign_key": key, "log": saida.strip(),
                    "ja_enviada": res.get("tipo") == "ja_enviada",
                    "alvo": {"campanha": entrega.get("campanha"),
                             "list_key": entrega.get("list_key"),
                             "list_name": entrega.get("list_name"),
                             "from_email": entrega.get("from_email"),
                             "origem": entrega.get("origem")}}

        raise EntradaInvalida(f"stage inválido: {stage}")
    except Exception as e:  # noqa: BLE001 — registra a falha do estágio antes de propagar
        _record_stage_error(sm, edition, stage, e)
        raise
    finally:
        if wd is not None:
            shutil.rmtree(wd, ignore_errors=True)


def add_pauta(edition, pauta):
    edition = _valida_edition_id(edition)
    if not pauta:
        raise EntradaInvalida("campo 'pauta' obrigatório")
    sm = _sm()
    raw = sm.store.read(f"content/{edition}.research.json")
    items = json.loads(raw) if raw else []
    items.insert(0, {"title": pauta.get("title", ""), "content": pauta.get("content", ""),
                     "date": "", "link": pauta.get("link", ""), "source": "Pauta manual",
                     "categories": ""})
    sm.store.write(f"content/{edition}.research.json", json.dumps(items, ensure_ascii=False, indent=2))
    return {"ok": True, "candidates": len(items)}


# --------------------------------------------------------------- campanhas (type)
CAMPAIGN_TYPES = ("news_auto", "manual_html")


def create_campaign(payload):
    """Registra a edição como campanha de um `type` (news_auto | manual_html). `type` é
    CAMPO no estado, não estágio: não mexe em STAGE_RANK. Bloqueia recriar com type
    divergente se a edição já saiu de 'empty' (evita estado híbrido). O conteúdo (HTML,
    subject) entra depois, no estágio generate (manual_html) ou no pipeline (news_auto)."""
    payload = payload or {}
    edition = _valida_edition_id(payload.get("edition"))
    etype = payload.get("type", "news_auto")
    if etype not in CAMPAIGN_TYPES:
        raise EntradaInvalida(f"type inválido: {etype!r} (use {' | '.join(CAMPAIGN_TYPES)})")
    sm = _sm()

    # A edição ganha id próprio (v1.8.0). `is not None`, e não `if campanha:`, pelo mesmo
    # motivo que o set_curadoria usa: com o teste de verdade, um `{"campanha": ""}` respondia
    # 200, pulava a checagem de existência e criava a edição na campanha padrão — o operador
    # ficava com confirmação escrita de ter criado na campanha certa.
    campanha = payload.get("campanha")
    prefixo, data = split_edition_id(edition)
    if campanha is None and prefixo is not None:
        # O id COMPOSTO declara a campanha sozinho, e é assim que ele aparece no `woow
        # status`, de onde o operador copia. Sem adotar o prefixo, colar
        # `woow-beauty--2026-09-15` sem `--campanha` gravava um state SEM o campo: o id dizia
        # uma campanha e `campanha_da_edicao` respondia `daily-drops`, com 200 e sem log. Os
        # links da Beauty entravam na memória da diária, o `curadoria status` da Beauty ficava
        # vazio, e o auditor de repetição — que atribui campanha pelo FORMATO DO ID — passava
        # a discordar do broker sobre a mesma edição.
        #
        # Adotar não conflita com a decisão 3 (divergência é recusada, nunca resolvida em
        # silêncio): aqui não há duas declarações discordando, há uma só.
        campanha = prefixo
    if campanha is not None:
        slug = _valida_slug(campanha)
        cadastro = get_curadoria(sm)["campanhas"]
        if slug not in cadastro:
            raise EntradaInvalida(
                f"campanha não encontrada: {slug!r}. Crie antes: curadoria criar --campanha {slug}")
        if not _campanha_ativa(cadastro[slug]):
            # Decisão 11: campanha desativada preserva memória e histórico, mas não aceita
            # edição nova. Fail-loud, como toda a porta de criação: criar edição numa
            # campanha desligada é erro de operação, não caminho de pesquisa.
            raise EntradaInvalida(
                f"campanha {slug!r} está desativada e não aceita edição nova. "
                f"Rode: campanha ativar --campanha {slug}")
        if prefixo is not None and prefixo != slug:
            # Divergência entre o id e a campanha é recusada, nunca resolvida em silêncio:
            # os dois são declaração do operador e um deles está errado.
            raise EntradaInvalida(
                f"o id {edition!r} é da campanha {prefixo!r}, mas --campanha diz {slug!r}. "
                f"Use um dos dois.")
        if prefixo is None and data:
            # Recebeu só a data: compõe. É isto que impede o sequestro da edição do dia —
            # `--edition 2026-09-15 --campanha woow-beauty` deixa de reescrever a edição do
            # Daily Drops e passa a criar `woow-beauty--2026-09-15`, um id que não existia.
            edition = edition_id(slug, data)
        elif prefixo is None and not data:
            # Chave legada sem data (`2026-w37`, `webinar-*`): não há o que compor, e o
            # campo `campanha` no state resolve sozinho. Segue o comportamento da 1.7.0.
            pass

    st = sm.get_state(edition)
    cur_type = st.get("type", "news_auto")
    cur_stage = st.get("stage", "empty")
    if cur_stage != "empty" and cur_type != etype:
        raise EntradaInvalida(
            f"edição {edition} já existe como '{cur_type}' em stage '{cur_stage}'; "
            f"resete antes de recriar como '{etype}' (admin: reset).")
    # `campanha` (qual newsletter recorrente) e `type` (qual pipeline roda) são ortogonais:
    # o Daily Drops e uma campanha nova podem ser os dois `news_auto` e ter regra de
    # curadoria diferente. Omitida, a edição herda a campanha padrão.
    patch = {"type": etype}
    if campanha is not None:
        # A guarda de sequestro fica, mas mudou de alcance. Para campanha não-padrão a
        # colisão deixou de ser possível: o id é exclusivo, e a composição acima garante que
        # a edição do Daily Drops daquele dia não é sequer tocada. O que sobra e continua
        # precisando de guarda é a padrão, cujo id segue sendo a data nua, e a chave legada
        # sem data, onde não há o que compor.
        if cur_stage != "empty" and campanha_da_edicao(st) != slug:
            raise EntradaInvalida(
                f"edição {edition} já é da campanha '{campanha_da_edicao(st)}' em stage "
                f"'{cur_stage}'; trocar para '{slug}' reescreveria a edição existente. "
                f"Use outra chave de edição, ou resete antes (admin: reset).")
        patch["campanha"] = slug
    sm.upsert_edition(edition, patch)  # sem stage:empty (no-op pela monotonia)
    return {"edition": edition, "type": etype, "stage": cur_stage,
            "campanha": campanha_da_edicao(sm.get_state(edition), edition)}


# --------------------------------------------------------------- listas (ZMA)
def _envmk_workdir():
    """Workdir mínimo só com .envmk (segredos ZMA) para rodar manage_lists.py."""
    d = Path(tempfile.mkdtemp(prefix="woow-lists-"))
    env = secrets_store.get_zma_gemini_env()
    (d / ".envmk").write_text("\n".join(f"{k}={v}" for k, v in env.items()), encoding="utf-8")
    return d


def _run_manage_lists(args):
    """Roda manage_lists.py num workdir e devolve o JSON da última linha do stdout."""
    wd = _envmk_workdir()
    try:
        out = _run_script(wd, "manage_lists.py", args)
        lines = [l for l in out.splitlines() if l.strip().startswith("{")]
        if not lines:
            raise RuntimeError(f"manage_lists.py sem JSON no stdout: {out[-400:]}")
        return json.loads(lines[-1])
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def get_active_list(sm=None):
    """Lista-alvo do envio diário. Estado mutável (settings.json no GCS) tem
    precedência; cai para delivery.list_key/list_name do newsletter.yaml."""
    sm = sm or _sm()
    raw = sm.store.read("settings.json")
    s = json.loads(raw) if raw else {}
    deliv = _delivery()
    return {"list_key": s.get("active_list_key") or deliv.get("list_key"),
            "list_name": s.get("active_list_name") or deliv.get("list_name"),
            "source": "settings" if s.get("active_list_key") else "config"}


def set_active_list(payload):
    """Grava a lista-alvo NA CAMPANHA (campanhas.json). Sem `campanha`, na padrão.

    Até a v1.7.0 isto escrevia `settings.json`, que é global. O global continua sendo LIDO
    como fallback (decisão 6) e deixa de ser ESCRITO: com duas campanhas, um alvo global é o
    alvo errado para pelo menos uma delas. Enquanto só existir a padrão o efeito prático é
    idêntico ao de antes, e um teste prende essa equivalência.

    Redireciona QUEM recebe a news — o CLI confirma antes de chamar."""
    payload = payload or {}
    list_key = payload.get("list_key")
    if not isinstance(list_key, str) or not list_key.strip():
        raise EntradaInvalida("campo 'list_key' obrigatório")
    r = set_curadoria({"op": "entrega", "campanha": payload.get("campanha"),
                       "list_key": list_key.strip(),
                       # nome vazio LIMPA: chave nova com o nome da lista antiga colado seria
                       # uma tela dizendo o nome de uma lista que não é mais a alvo.
                       "list_name": payload.get("list_name") or "",
                       "_email": payload.get("_email", "")})
    e = _entrega_da_campanha(r["campanhas"].get(r["campanha"]) or {})
    return {"campanha": r["campanha"], "active_list_key": e.get("list_key", ""),
            "active_list_name": e.get("list_name", ""),
            "set_by": r["set_by"], "set_at": r["set_at"]}


# --------------------------------------------------------------- remetente (sender)
def _verified_senders():
    """Allowlist de senders sabidamente verificados no ZMA (fallback offline quando o
    ZMA não expõe listagem de Senders). Config em newsletter.yaml delivery.verified_senders;
    default: o from_email do delivery (hoje patrick@)."""
    deliv = _delivery()
    vs = deliv.get("verified_senders")
    if isinstance(vs, str):
        vs = [vs]
    return [e.strip().lower() for e in (vs or [deliv.get("from_email", "")]) if e and e.strip()]


def _check_sender_verified(from_email):
    """Diz se `from_email` consta como verificado. Tenta a listagem de Senders do ZMA ao
    vivo (send_zma --list-senders); se indisponível, cai na allowlist configurada. Devolve
    (verified: True|False, source). source='zma' quando confirmado ao vivo, 'allowlist' senão."""
    email = (from_email or "").strip().lower()
    try:  # tentativa ao vivo (endpoint real do ZMA — confirmar por probe)
        senders = (_run_manage_or_send_senders() or {}).get("senders")
        if isinstance(senders, list) and senders:
            verified = {(s.get("email") or "").strip().lower()
                        for s in senders if s.get("verified")}
            return (email in verified, "zma")
    except Exception as exc:  # noqa: BLE001 — endpoint pode não existir; cai na allowlist
        print(f"[sender] listagem ZMA indisponível ({exc}); usando allowlist")
    return (email in _verified_senders(), "allowlist")


def get_active_sender(sm=None):
    """Remetente do envio (GLOBAL: vale p/ news_auto e manual). Estado mutável
    (settings.json) tem precedência; cai para delivery.from_email/from_name do
    newsletter.yaml. Espelha get_active_list."""
    sm = sm or _sm()
    s = json.loads(sm.store.read("settings.json") or "{}")
    deliv = _delivery()
    return {"from_email": s.get("active_from_email") or deliv.get("from_email"),
            "from_name": s.get("active_from_name") or deliv.get("from_name"),
            "source": "settings" if s.get("active_from_email") else "config"}


def set_sender(payload):
    """Grava o remetente NA CAMPANHA (campanhas.json). Sem `campanha`, na padrão.

    Mesma mudança de escopo do `set_active_list`, e pela mesma razão. NÃO bloqueia sender
    não verificado: grava e avisa (o ZMA barra no envio com 6610). O CLI confirma antes
    quando verified=False.

    A checagem ao vivo no ZMA fica AQUI, e não na op `entrega` do set_curadoria: esta é a
    porta dedicada a remetente, e é a única que vale pagar uma chamada de rede."""
    payload = payload or {}
    from_email = (payload.get("from_email") or "").strip()
    if not from_email or "@" not in from_email:
        raise EntradaInvalida("campo 'from_email' obrigatório (email válido)")
    campos = {"from_email": from_email}
    if payload.get("from_name") is not None:
        # ausente PRESERVA o nome gravado, como fazia o `or s.get("active_from_name")` de
        # antes: trocar só o endereço não pode apagar o nome que aparece na caixa de entrada.
        campos["from_name"] = payload["from_name"]
    r = set_curadoria({"op": "entrega", "campanha": payload.get("campanha"), **campos,
                       "_email": payload.get("_email", "")})
    e = _entrega_da_campanha(r["campanhas"].get(r["campanha"]) or {})
    verified, source = _check_sender_verified(from_email)
    out = {"campanha": r["campanha"], "active_from_email": e.get("from_email", ""),
           "active_from_name": e.get("from_name", ""),
           "verified": verified, "verified_source": source,
           "set_by": r["set_by"], "set_at": r["set_at"]}
    if verified is not True:
        out["warning"] = (f"'{from_email}' não consta como Sender verificado no ZMA; se o "
                          f"envio falhar com erro 6610, verifique o remetente no painel ZMA.")
    return out


def get_senders():
    """Senders do ZMA (best-effort) + o remetente ativo do envio. Se a listagem ao vivo do
    ZMA não estiver disponível, devolve a allowlist configurada como verified_senders."""
    active = get_active_sender()
    try:
        res = _run_manage_or_send_senders()
    except Exception as exc:  # noqa: BLE001
        res = {"senders": None, "note": f"listagem ZMA indisponível: {exc}"}
    if not res.get("senders"):
        res["verified_senders"] = _verified_senders()
    res["active"] = active
    return res


def _run_manage_or_send_senders():
    """Roda send_zma.py --list-senders num workdir com .envmk e devolve o JSON."""
    wd = _envmk_workdir()
    try:
        out = _run_script(wd, "send_zma.py", ["--list-senders"])
        lines = [l for l in out.splitlines() if l.strip().startswith("{")]
        return json.loads(lines[-1]) if lines else {"senders": None}
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def set_html(payload):
    """Override de HTML por edição, sem redeploy: republica o HTML no bucket público e
    atualiza o preview_url da edição. NÃO mexe em stage/type — o template versionado no Git
    segue canônico; isto é override pontual por edição. Avisa se a edição já foi enviada."""
    payload = payload or {}
    edition = payload.get("edition")
    html = payload.get("html")
    if not edition or not html:
        raise EntradaInvalida("campos 'edition' e 'html' obrigatórios")
    edition = _valida_edition_id(edition)
    sm = _sm()
    st = sm.get_state(edition)
    # tempdir mínimo: set_html só escreve o HTML e publica (não precisa dos secrets do _workdir).
    wd = Path(tempfile.mkdtemp(prefix=f"woow-sethtml-{edition}-"))
    (wd / "renders").mkdir()
    try:
        _write_render_html(wd, edition, html)
        html_url, _ = _publish_edition_html(sm, wd, edition, "set_html", by=payload.get("_email", ""))
    finally:
        shutil.rmtree(wd, ignore_errors=True)
    sm.upsert_edition(edition, {"preview_url": html_url})
    out = {"edition": edition, "preview_url": html_url, "stage": st.get("stage", "empty"),
           "versions": len(sm.get_state(edition).get("html_history") or [])}
    if st.get("stage") == "sent":
        out["warning"] = "edição já foi ENVIADA; o override altera só o preview, não reenvia."
    return out


def list_lists():
    """getmailinglists (nome + listkey) + a lista-alvo ativa do envio diário."""
    res = _run_manage_lists(["list"])
    res["active"] = get_active_list()
    return res


def create_list(payload):
    """Cria lista ZMA (até 10 emails/call, batching no script). payload: name, emails
    (lista ou CSV), description?. Devolve {ok, listkey, listname, count}."""
    payload = payload or {}
    name = payload.get("name")
    emails = payload.get("emails")
    if not name or not emails:
        raise EntradaInvalida("campos 'name' e 'emails' obrigatórios")
    if isinstance(emails, list):
        emails = ",".join(emails)
    args = ["create", "--name", name, "--emails", emails]
    if payload.get("description"):
        args += ["--description", payload["description"]]
    return _run_manage_lists(args)


def get_queue():
    return _sm().get_queue()


# 4 por campanha porque era esse o tamanho da janela global de antes: com uma campanha só —
# a realidade de hoje — o `metrics` mostra exatamente as mesmas 4 edições que mostrava.
METRICS_POR_CAMPANHA = 4
METRICS_TETO_GLOBAL = 12


def _ultimas_enviadas(queue):
    """As últimas enviadas de CADA campanha, por data, com teto global.

    Ordena por `date` e não pela chave: a fila é ordenada lexicograficamente pelo id, e id
    composto ordena depois de qualquer data. O desempate pelo id mantém determinismo quando
    duas edições da mesma campanha têm a mesma data.

    O teto é aplicado em RODÍZIO — a mais recente de cada campanha, depois a segunda de cada,
    e assim por diante — e não por recência global. Por recência, `4 x 12` comporta três
    campanhas e a quarta em diante some inteira: a que publica com menos frequência perde
    todas as vagas para as diárias, que é exatamente o defeito que este recorte existe para
    consertar, entrando de novo pela porta do teto."""
    por_campanha = {}
    for e in (queue.get("editions") or []):
        if e.get("stage") != "sent":
            continue
        por_campanha.setdefault(e.get("campanha") or CAMPANHA_PADRAO, []).append(e)

    filas = []
    for _slug, linhas in sorted(por_campanha.items()):
        linhas.sort(key=lambda e: ((e.get("date") or ""), e.get("edition") or ""))
        filas.append(linhas[-METRICS_POR_CAMPANHA:])

    escolhidas = []
    for rodada in range(METRICS_POR_CAMPANHA):
        for fila in filas:
            # -1 é a mais recente daquela campanha, -2 a seguinte, e assim por diante.
            if rodada < len(fila):
                escolhidas.append(fila[-1 - rodada])
            if len(escolhidas) >= METRICS_TETO_GLOBAL:
                break
        if len(escolhidas) >= METRICS_TETO_GLOBAL:
            break
    escolhidas.sort(key=lambda e: ((e.get("date") or ""), e.get("edition") or ""))
    return escolhidas


def _refresh_metrics(sm):
    """Atualiza no estado (GCS) as métricas ZMA das últimas edições enviadas. Cada
    edição é isolada por try/except: uma falha do Zoho numa não impede as outras.
    Devolve o payload usado pela rota /metrics.

    O recorte é POR CAMPANHA, e isso não é comodidade de relatório: era um defeito silencioso
    que a identidade da edição (v1.8.0) acendia. O `[-4:]` global saía de uma fila ordenada
    pela CHAVE (`state_manager._rebuild_queue`), e `'w' > '2'` em ASCII — no instante em que
    existisse a primeira edição `woow-*--<data>`, as quatro últimas passavam a ser sempre as
    do slug alfabeticamente maior e o Daily Drops SUMIA do /metrics, sem exceção e sem log,
    com a rota devolvendo 200 e as edições erradas. Uma newsletter semanal teria o mesmo
    destino assim que a diária ocupasse a janela.

    O teto global existe porque cada edição aqui é uma chamada de rede ao ZMA dentro de uma
    request: sem ele, N campanhas multiplicariam o tempo do /metrics por N."""
    env = secrets_store.get_zma_gemini_env()
    sent = _ultimas_enviadas(sm.get_queue())
    out = []
    for e in sent:
        st = sm.get_state(e["edition"])
        if st.get("campaign_key"):
            try:
                m = zma_metrics.fetch(env, st["campaign_key"])
            except Exception as exc:  # noqa: BLE001 — 1 edição não pode quebrar o resto
                print(f"[metrics] {e['edition']} falhou: {exc}")
                m = None
            if m:
                st["metrics"] = {**m, "fetched_at": datetime.now(BRT).isoformat(timespec="seconds")}
                sm.upsert_edition(e["edition"], {"metrics": st["metrics"]})
        out.append({"edition": e["edition"], "subject": st.get("subject", ""),
                    "metrics": st.get("metrics", {}), "cost": st.get("cost", {})})
    return {"editions": out}


def get_metrics(payload=None):
    """Métricas das últimas enviadas. Com `campanha`, só as daquela.

    O filtro é aplicado DEPOIS do refresh e não dentro dele: o refresh já tem teto próprio
    (`METRICS_TETO_GLOBAL`) e é ele que paga as chamadas de rede ao ZMA. Filtrar antes faria
    cada operador olhando a própria campanha disparar um refresh que não atualiza as outras,
    e as métricas das outras envelheceriam sem ninguém ver."""
    payload = payload or {}
    sm = _sm()
    out = _refresh_metrics(sm)
    bruto = payload.get("campanha")
    if bruto in (None, ""):
        return out
    slug = _valida_campanha_existente(sm, bruto)
    fila = {l.get("edition"): (l.get("campanha") or CAMPANHA_PADRAO)
            for l in (sm.get_queue().get("editions") or [])}
    return {**out, "campanha": slug,
            "editions": [e for e in out["editions"]
                         if fila.get(e.get("edition"), CAMPANHA_PADRAO) == slug]}


def do_sync():
    """O cron diário bate aqui. Refresca as métricas ZMA ANTES de espelhar o estado;
    falha do Zoho é logada mas NÃO derruba o espelho (o painel continua atualizado)."""
    sm = _sm()
    try:
        _refresh_metrics(sm)
    except Exception as exc:  # noqa: BLE001 — refresh global falho não pode parar o sync
        print(f"[sync] metrics refresh falhou: {exc}")
    return sm.sync_to_firebase()


def reset_edition(edition):
    edition = _valida_edition_id(edition)
    _queue, indice_ok = _sm().reset_edition(edition)
    out = {"reset": edition}
    if not indice_ok:
        # O reset aconteceu, o índice não acompanhou. Sem dizer isso, o operador recebe 200 e
        # a memória segue barrando a pauta das edições SEGUINTES com links de uma edição que,
        # segundo o estado, não existe mais.
        out["aviso"] = ("a edição foi resetada, mas o índice de publicados não foi "
                        "reconstruído (veja o log). Rode `curadoria rebuild` para "
                        "sincronizar, senão a memória segue barrando pauta com os links "
                        "dela.")
    return out


# --------------------------------------------------------------- fontes (feeds RSS)
SOURCES_KEY = "sources.json"
SOURCE_TESTS_KEY = "sources-tests.json"
_SOURCE_OPS = ("add", "remove", "enable", "disable", "set-url")


def _norm_url(u):
    return (u or "").strip().rstrip("/").lower()


def _norm_name(n):
    return re.sub(r"\s+", " ", (n or "").strip()).lower()


def _validate_url(url):
    u = (url or "").strip()
    if not re.match(r"^https?://[^\s/]+", u):
        raise EntradaInvalida(f"URL inválida: {url!r} (precisa começar com http:// ou https://)")
    return u


FORMATO_PADRAO = "daily-drops"
# As únicas chaves do newsletter.yaml que um perfil de campanha pode tocar. Fechada de
# propósito: o que está FORA dela é segredo (`gemini.api_key_env`, `gemini.endpoint`), custo
# (os modelos) e alvo de entrega (`delivery`), e nada disso passa por config de operador sem
# revisão. A entrega já é resolvida por args no send, pela precedência da decisão 6.
_PERFIL_CHAVES = ("formato", "research.days_lookback", "research.max_per_source",
                  "gemini.pool_to_writer")


def _formatos():
    """Formatos editoriais do `config/formatos.yaml`. NUNCA levanta.

    Arquivo ausente ou ilegível devolve só o formato de hoje, que é exatamente o
    comportamento de antes da v1.8.0: `write.md` mais `woow-daily-drops.html.j2`. O default
    É o comportamento atual, e é ele que a suíte antiga prende."""
    padrao = {FORMATO_PADRAO: {"prompt_write": "write.md",
                               "template": "woow-daily-drops.html.j2",
                               "campos_obrigatorios": ["cabecalho", "titulo_edicao",
                                                       "sumario", "manchete"],
                               "descricao": "WooW! Daily Drops"}}
    try:
        raw = yaml.safe_load((CONFIG / "formatos.yaml").read_text(encoding="utf-8")) or {}
        achados = raw.get("formatos")
        if not isinstance(achados, dict) or not achados:
            return padrao
        out = {}
        for nome, cfg in achados.items():
            if isinstance(nome, str) and isinstance(cfg, dict) and cfg.get("prompt_write"):
                out[nome] = cfg
        return out or padrao
    except Exception as exc:  # noqa: BLE001
        print(f"[formato] formatos.yaml ilegível ({exc}); usando o formato de hoje")
        return padrao


def _merge_perfil(base, perfil):
    """Base do container + perfil da campanha, chave a chave, contra uma lista FECHADA.

    Merge por chave e NÃO substituição de documento. Deixar o operador substituir o YAML
    inteiro poria segredo, custo e alvo de entrega numa superfície sem revisão, e um perfil
    incompleto quebraria o pipeline no meio, longe de quem escreveu. Chave fora da lista é
    ignorada com aviso, nunca gravada: incluindo a forma ANINHADA (`{"gemini": {...}}`), que
    é a que um operador tentaria por analogia com o YAML e a que passaria despercebida se a
    guarda só olhasse as pontilhadas."""
    out = copy.deepcopy(base if isinstance(base, dict) else {})
    for chave, valor in sorted((perfil or {}).items()):
        if chave not in _PERFIL_CHAVES:
            print(f"[perfil] chave ignorada (fora do perfil de campanha): {chave!r}")
            continue
        partes = chave.split(".")
        alvo = out
        for p in partes[:-1]:
            filho = alvo.get(p)
            if not isinstance(filho, dict):
                filho = {}
                alvo[p] = filho
            alvo = filho
        alvo[partes[-1]] = valor
    return out


def _write_newsletter_yaml(path, campanha, sm=None):
    """Aplica o perfil da campanha no newsletter.yaml JÁ COPIADO para o workdir.

    Irmão do `_write_feeds_yaml`. Duas escolhas que valem registro:

    1. Sem perfil, não reescreve nada. Um round-trip por `yaml.safe_dump` apagaria os
       comentários do arquivo (que são metade da documentação daquela config) e reordenaria
       o documento sem necessidade, e a campanha padrão — a única que existe hoje — não tem
       perfil. O caminho de retrocompat é o caminho que não toca no arquivo.
    2. NUNCA levanta. `_workdir` roda em TODO estágio, `send` incluído, e perfil podre não
       pode derrubar um envio: o YAML do container fica como está, que é o comportamento de
       antes da v1.8.0. Mesma política do fallback de sources.json."""
    try:
        _slug, regra, _doc = _regra(sm or _sm(), campanha)
        perfil = _perfil_da_campanha(regra)
        formato = _formato_da_campanha(regra)
        if formato:
            perfil["formato"] = formato
        if not perfil:
            return
        base = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        doc = _merge_perfil(base, perfil)
        path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False),
                        encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[perfil] não apliquei o perfil de {campanha!r}: {exc}")


def _write_feeds_yaml(path, feeds):
    """Grava a lista de fontes no formato que o research.py lê."""
    path.write_text(yaml.safe_dump({"feeds": feeds}, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")


def _seed_feeds():
    """Fontes do feeds.yaml versionado no container — o ponto de partida, usado enquanto
    ninguém tiver editado pela skill."""
    raw = yaml.safe_load((CONFIG / "feeds.yaml").read_text(encoding="utf-8")) or {}
    return [{"source": f.get("source", ""), "url": f.get("url", ""),
             "enabled": bool(f.get("enabled", True)), "added_by": "", "added_at": "",
             "note": f.get("note", "") or "", "last_test": None}
            for f in (raw.get("feeds") or [])]


def get_sources_report(payload=None, sm=None):
    """O que o `sources list` mostra: as fontes mais o quanto cada uma entregou de verdade.
    Fica separado de `get_sources` porque aquele roda em TODO workdir (via `_effective_feeds`)
    e não pode pagar a leitura do índice de publicados a cada estágio do pipeline."""
    payload = payload or {}
    sm = sm or _sm()
    base = get_sources(sm)
    try:
        contrib = contribuicao_por_fonte(sm, payload.get("campanha"))
    except EntradaInvalida:
        # Deixa passar: campanha inexistente é erro do operador e tem que virar 400. Engolir
        # aqui devolvia 200 com contribuição zerada, e a tela então acusava TODA fonte ativa
        # de "nunca publicou" e recomendava desativar. Um typo de uma letra virava conselho
        # acionável para desligar fonte que funciona, e desligar fonte encolhe a pauta, que é
        # o piso de 3 blocos do generate. Pior que o silêncio que a guarda queria evitar.
        raise
    except Exception as exc:  # noqa: BLE001 — enfeite não pode derrubar a lista de fontes
        print(f"[sources] não calculei a contribuição por fonte: {exc}")
        return base
    por_fonte = contrib["por_fonte"]
    # `entra`: a fonte está ATIVA no cadastro global E dentro da seleção desta campanha. Sem
    # esta marca, a tela de fontes de uma campanha com seleção mostra dez fontes ativas e
    # nenhuma pista de que só duas são pesquisadas, e a pergunta "por que a pauta veio curta"
    # não tem resposta em lugar nenhum.
    sel = _fontes_da_campanha(_regra(sm, contrib["campanha"])[1])
    entram = {_norm_name(f.get("source")) for f in _effective_feeds(sm, contrib["campanha"])}
    feeds = [{**f, "entra": _norm_name(f.get("source")) in entram,
              **(por_fonte.get(f.get("source")) or
                 {"publicadas": 0, "materias": 0, "barradas": 0})}
             for f in base["feeds"]]
    return {**base, "feeds": feeds, "campanha": contrib["campanha"],
            "selecao": sel,
            "edicao_referencia": contrib["edicao_referencia"],
            "edicoes_na_memoria": contrib.get("edicoes_na_memoria")}


def get_sources(sm=None):
    """Fontes da pesquisa. Estado mutável (sources.json no GCS) tem precedência; sem ele,
    devolve o seed do feeds.yaml. Espelha get_active_list/get_active_sender."""
    sm = sm or _sm()
    raw = sm.store.read(SOURCES_KEY)
    if not raw:
        base = {"feeds": _seed_feeds(), "source": "config",
                "set_by": "", "set_at": ""}
    else:
        try:
            d = json.loads(raw)
            if not isinstance(d, dict) or not isinstance(d.get("feeds") or [], list):
                raise ValueError("shape inesperado (esperava objeto com 'feeds')")
            base = {"feeds": d.get("feeds") or [], "source": "state",
                    "set_by": d.get("set_by", ""), "set_at": d.get("set_at", "")}
        except (ValueError, TypeError) as exc:  # editado à mão no console do GCS, p.ex.
            # Cair no seed é o menor mal: a alternativa é derrubar TODO estágio, inclusive
            # um send que nada tem a ver com fontes. A origem denuncia o problema na lista.
            print(f"[sources] sources.json ilegível ({exc}); usando o seed do feeds.yaml")
            base = {"feeds": _seed_feeds(), "source": "config-fallback",
                    "set_by": "", "set_at": ""}
    return {**base, **_merge_tests(sm, base["feeds"])}


def _read_tests(sm):
    return _read_state_json(sm, SOURCE_TESTS_KEY, {})


def _esquece_teste(sm, nome):
    """Descarta o último teste de uma fonte. Os testes são chaveados por NOME, então sem
    isto trocar a URL (ou remover e recadastrar) fazia o resultado da URL VELHA reaparecer
    colado na nova, dizendo 'ok' sobre um endereço que ninguém mediu."""
    doc = _read_tests(sm)
    por_fonte = doc.get("por_fonte") or {}
    if por_fonte.pop(_norm_name(nome), None) is not None:
        doc["por_fonte"] = por_fonte
        sm.store.write(SOURCE_TESTS_KEY, json.dumps(doc, ensure_ascii=False, indent=2))


def _merge_tests(sm, feeds):
    """Cola o último teste de cada fonte, que mora em chave própria.

    Separado de propósito: `sources test` é diagnóstico e não pode materializar a lista.
    Gravar o resultado dentro do sources.json fazia o primeiro teste congelar o
    feeds.yaml do container para sempre — fonte nova no YAML versionado passaria a ser
    ignorada, sem erro e sem aviso."""
    testes = _read_tests(sm)
    por_fonte = testes.get("por_fonte") or {}
    for f in feeds:
        f["last_test"] = por_fonte.get(_norm_name(f.get("source"))) or f.get("last_test")
    return {"tested_by": testes.get("tested_by", ""), "tested_at": testes.get("tested_at", "")}


def _effective_feeds(sm=None, campanha=None):
    """Só as fontes ativas, no formato {source, url} que o research.py consome. Com
    `campanha`, aplica também a seleção daquela campanha, DEPOIS do `enabled`.

    Cadastro é global, seleção é por campanha (decisão 5): uma fonte que dá 403 dá 403 para
    todo mundo, e duplicar o cadastro duplicaria o diagnóstico e o `last_test`.

    A seleção NÃO cai para "todas" quando não casa com nada (decisão 12): pesquisar na fonte
    errada não é o mesmo defeito que pesquisar demais. Sem fonte, a pesquisa sai curta, o
    alerta de pauta da v1.7.0 dispara e o generate falha em MIN_BLOCOS, que é o contrato que
    já existe. O fail-open aqui faria a campanha de beleza pesquisar em varejo e ninguém
    notaria até ler a edição."""
    ativos = [{"source": f.get("source", ""), "url": f.get("url", "")}
              for f in get_sources(sm)["feeds"] if f.get("enabled", True)]
    if campanha is None:
        return ativos
    try:
        _slug, regra, _doc = _regra(sm or _sm(), campanha)
    except Exception as exc:  # noqa: BLE001 — roda em TODO estágio, send incluído
        print(f"[fontes] não li a seleção de {campanha!r} ({exc}); usando todas as ativas")
        return ativos
    sel = _fontes_da_campanha(regra)
    if sel["modo"] != "lista":
        return ativos
    querem = {_norm_name(n) for n in sel["nomes"]}
    return [f for f in ativos if _norm_name(f.get("source")) in querem]


def _campanha_da_edicao_id(edition, sm=None, st=None):
    """Campanha de uma edição, para resolver fontes, perfil e entrega. NUNCA levanta.

    O campo do state é a autoridade e o id só carrega (decisão 3); sem state gravado — que é
    o caso na criação — vale o prefixo do id. Não conhecer a campanha não pode derrubar um
    estágio, então o último degrau é a padrão, que é o comportamento de antes da v1.8.0."""
    try:
        st = st if st is not None else (sm or _sm()).get_state(edition)
        return campanha_da_edicao(st, edition)
    except Exception as exc:  # noqa: BLE001
        print(f"[campanha] não resolvi a campanha de {edition}: {exc}")
        return CAMPANHA_PADRAO


def _write_sources(sm, feeds, cur, updates):
    """Grava sources.json. Só EDIÇÃO escreve aqui: teste vai para SOURCE_TESTS_KEY, senão
    um diagnóstico materializaria a lista e congelaria o feeds.yaml do container."""
    doc = {"feeds": feeds,
           "set_by": cur.get("set_by", ""), "set_at": cur.get("set_at", "")}
    doc.update(updates)
    sm.store.write(SOURCES_KEY, json.dumps(doc, ensure_ascii=False, indent=2))
    return doc


def _find_source(feeds, name=None, url=None):
    if name:
        n = _norm_name(name)
        for f in feeds:
            if _norm_name(f.get("source")) == n:
                return f
    if url:
        u = _norm_url(url)
        for f in feeds:
            if _norm_url(f.get("url")) == u:
                return f
    return None


def _valida_selecao_de_fontes(sm, modo, nomes):
    """Valida a seleção ANTES de gravar, e devolve (modo, nomes canônicos do cadastro).

    Recusa aqui, e não na leitura, porque aqui o operador ainda está olhando: ao vivo, o
    efeito de uma seleção que não casa com nada é pauta curta amanhã de manhã, com o generate
    falhando no piso de 3 blocos e ninguém sabendo por quê. Os nomes gravados são os do
    cadastro, não os digitados: guardar 'glossy' e comparar com 'Glossy' funcionaria hoje
    (`_norm_name` nos dois lados) e quebraria no dia em que alguém comparasse cru."""
    if modo not in FONTES_MODOS:
        raise EntradaInvalida(
            f"modo de fontes inválido: {modo!r}. Use um de: {', '.join(FONTES_MODOS)}")
    if modo == "todas":
        return "todas", []
    if not isinstance(nomes, list):
        raise EntradaInvalida("campo 'nomes' tem que ser uma lista de nomes de fonte")
    pedidos = [n.strip() for n in nomes if isinstance(n, str) and n.strip()]
    if not pedidos:
        raise EntradaInvalida(
            "seleção vazia: 'lista' sem nome nenhum deixaria a campanha sem nenhuma fonte. "
            "Para pesquisar em tudo, use modo 'todas'.")
    cadastro = {_norm_name(f.get("source")): f.get("source", "")
                for f in get_sources(sm)["feeds"]}
    faltando = [n for n in pedidos if _norm_name(n) not in cadastro]
    if faltando:
        raise EntradaInvalida(
            f"fonte(s) não encontrada(s) no cadastro: {', '.join(repr(n) for n in faltando)}. "
            f"Rode: sources list")
    canonicos, vistos = [], set()
    for n in pedidos:
        chave = _norm_name(n)
        if chave not in vistos:
            vistos.add(chave)
            canonicos.append(cadastro[chave])
    ativos = {_norm_name(f.get("source")) for f in get_sources(sm)["feeds"]
              if f.get("enabled", True)}
    if not (vistos & ativos):
        raise EntradaInvalida(
            f"seleção resolve para nenhuma fonte ATIVA: {', '.join(canonicos)} "
            f"está(ão) desativada(s) no cadastro. Rode: sources list")
    return "lista", canonicos


def _guard_last_active(feeds, target):
    """Impede deixar a pesquisa sem nenhuma fonte: o research passaria a rodar vazio e
    ninguém perceberia (a edição sai sem candidatos, não com erro)."""
    ativas = [f for f in feeds if f.get("enabled", True)]
    if target.get("enabled", True) and len(ativas) <= 1:
        raise EntradaInvalida("esta é a última fonte ativa; adicione outra antes de desativar ou remover")


def set_sources(payload):
    """Edita a lista de fontes em sources.json (GCS). Operador faz sozinho, sem redeploy.
    op: add | remove | enable | disable | set-url."""
    payload = payload or {}
    op = (payload.get("op") or "").strip().lower()
    if op not in _SOURCE_OPS:
        raise EntradaInvalida(f"op inválida: {op!r}. Use uma de: {', '.join(_SOURCE_OPS)}")
    name = payload.get("source") or payload.get("name")
    url = payload.get("url")
    email = payload.get("_email", "")
    now = datetime.now(BRT).isoformat(timespec="seconds")
    sm = _sm()
    cur = get_sources(sm)
    feeds = [dict(f) for f in cur["feeds"]]

    if op == "add":
        if not (name or "").strip():
            raise EntradaInvalida("campo 'source' obrigatório (nome da fonte)")
        url = _validate_url(url)
        if _find_source(feeds, name=name):
            raise EntradaInvalida(f"já existe uma fonte chamada {name!r}")
        if _find_source(feeds, url=url):
            raise EntradaInvalida(f"já existe uma fonte com essa URL: {url}")
        lt = payload.get("last_test")
        if isinstance(lt, dict):  # resultado do probe que o CLI rodou antes de confirmar
            lt = {**lt, "at": lt.get("at") or now}
        alvo = {"source": name.strip(), "url": url, "enabled": True, "added_by": email,
                "added_at": now, "note": payload.get("note", "") or "", "last_test": lt}
        feeds.append(alvo)
    else:
        alvo = _find_source(feeds, name=name, url=None if op == "set-url" else url)
        if not alvo:
            raise EntradaInvalida(f"fonte não encontrada: {(name or url)!r}. Rode: sources list")
        if op == "set-url":
            url = _validate_url(url)
            outra = _find_source([f for f in feeds if f is not alvo], url=url)
            if outra:
                raise EntradaInvalida(f"essa URL já é da fonte {outra.get('source')!r}")
            alvo["url"] = url
            alvo["last_test"] = None  # URL nova, teste antigo não vale mais
            _esquece_teste(sm, alvo.get("source"))  # senão o merge o ressuscita pelo nome
        elif op == "enable":
            alvo["enabled"] = True
        elif op == "disable":
            _guard_last_active(feeds, alvo)
            alvo["enabled"] = False
        elif op == "remove":
            _guard_last_active(feeds, alvo)
            feeds = [f for f in feeds if f is not alvo]
            _esquece_teste(sm, alvo.get("source"))

    doc = _write_sources(sm, feeds, cur, {"set_by": email, "set_at": now})
    return {"op": op, "source": alvo.get("source"), "feeds": doc["feeds"],
            "active": len([f for f in doc["feeds"] if f.get("enabled", True)]),
            "set_by": email, "set_at": now}


def _probe_feeds(feeds):
    """Baixa cada feed rodando research.py --test-feeds num workdir mínimo (sem segredos).
    Devolve uma linha por fonte: found, kept e o erro real (403/404/timeout)."""
    wd = Path(tempfile.mkdtemp(prefix="woow-feedtest-"))
    (wd / "config").mkdir()
    try:
        _write_feeds_yaml(wd / "config" / "feeds.yaml", feeds)
        (wd / "config" / "newsletter.yaml").write_text(
            (CONFIG / "newsletter.yaml").read_text(encoding="utf-8"), encoding="utf-8")
        out = _run_script(wd, "research.py", ["--test-feeds"])
        lines = [l for l in out.splitlines() if l.strip().startswith("{")]
        if not lines:
            raise RuntimeError(f"research.py --test-feeds sem JSON no stdout: {out[-400:]}")
        return json.loads(lines[-1]).get("report", [])
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def test_sources(payload=None):
    """Testa as fontes DE DENTRO DO BROKER, que é de onde a pesquisa busca de verdade:
    publisher que bloqueia IP de datacenter só aparece neste caminho, nunca na máquina
    do operador. Três formas:
      {}                      -> todas as ativas, grava o resultado em last_test
      {"source": "Nome"}      -> só essa fonte (mesmo desativada), grava last_test
      {"url": "..."}          -> URL avulsa ainda não cadastrada, não grava nada
    """
    payload = payload or {}
    url = (payload.get("url") or "").strip()
    name = payload.get("source") or payload.get("name")
    sm = _sm()
    cur = get_sources(sm)
    feeds = [dict(f) for f in cur["feeds"]]

    if url:  # probe de URL nova (usado pelo `sources add` antes de gravar)
        return {"report": _probe_feeds([{"source": name or url, "url": _validate_url(url)}]),
                "persisted": False}

    if name:
        alvo = _find_source(feeds, name=name)
        if not alvo:
            raise EntradaInvalida(f"fonte não encontrada: {name!r}. Rode: sources list")
        cand = [alvo]
    else:
        cand = [f for f in feeds if f.get("enabled", True)]
    if not cand:
        return {"report": [], "persisted": False}

    report = _probe_feeds([{"source": f.get("source", ""), "url": f.get("url", "")} for f in cand])
    at = datetime.now(BRT).isoformat(timespec="seconds")
    doc = _read_tests(sm)
    por_fonte = doc.get("por_fonte") or {}
    for r in report:
        por_fonte[_norm_name(r.get("source"))] = {
            "status": "erro" if r.get("error") else "ok", "found": r.get("found", 0),
            "kept": r.get("kept", 0), "error": r.get("error"), "at": at}
    sm.store.write(SOURCE_TESTS_KEY, json.dumps(
        {"por_fonte": por_fonte, "tested_by": payload.get("_email", ""), "tested_at": at},
        ensure_ascii=False, indent=2))
    return {"report": report, "persisted": True, "at": at}


# ------------------------------------------------------- curadoria (regra por campanha)
# A regra do que NÃO pode voltar à pauta é da campanha, não da edição: a edição herda.
# `campanhas.json` é EDITADO pelo operador; `publicados/<campanha>.json` é DERIVADO dos
# states enviados. Ficam separados pelo mesmo motivo que sources.json e sources-tests.json
# ficam: gravar derivado dentro do arquivo de edição congela a fonte na primeira escrita.
CAMPANHAS_KEY = "campanhas.json"
_CURADORIA_OPS = ("criar", "janela", "titulo", "bloquear", "liberar", "remover",
                  "fontes", "entrega", "formato", "ativar", "desativar",
                  "temas", "variedade", "regras", "fechamento")
TITULO_MODOS = ("relatorio", "on", "off")


def _research_cfg():
    """Seção research do newsletter.yaml. `.get` com default em tudo: o `_probe_feeds`
    copia este YAML e um deploy parcial não pode virar KeyError no meio da pesquisa."""
    raw = yaml.safe_load((CONFIG / "newsletter.yaml").read_text(encoding="utf-8")) or {}
    return raw.get("research") or {}


def _janela_padrao():
    return int(_research_cfg().get("published_memory_days", 14))


def _campanha_nova(nome="", email="", janela=None):
    return {"nome": nome or "", "janela_dias": _janela_padrao() if janela is None else janela,
            "titulo_modo": "relatorio", "bloqueados": [], "liberados": [],
            # Campanha nova nasce ATIVA, pesquisando em tudo, sem alvo próprio e sem formato
            # próprio: herda o global em tudo o que não escolher. Quem NÃO nasce ligado é o
            # envio — o SCHEDULE_DEFAULTS mantém `enabled: false` e `auto_send: false`.
            "ativa": True, "fontes": {"modo": "todas"}, "entrega": {}, "formato": "",
            "perfil": {},
            "set_by": email, "set_at": datetime.now(BRT).isoformat(timespec="seconds")}


# Campanha gravada pela v1.7.0 não tem `ativa`, `fontes`, `entrega`, `formato` nem `perfil`.
# Os acessores abaixo são o ÚNICO lugar que decide o que a ausência significa, pelo mesmo
# motivo de `campanha_da_edicao`: espalhar `regra.get("ativa", True)` por seis chamadores é
# onde um deles lê a ausência como desligada e a newsletter para de sair sem ninguém mexer.
FONTES_MODOS = ("todas", "lista")
_ENTREGA_CAMPOS = ("list_key", "list_name", "from_email", "from_name")


def _campanha_ativa(regra):
    """Ausente é ATIVA. As campanhas que estão gravadas em produção hoje não têm o campo, e
    ler a ausência como desligada tiraria a Daily Drops do tick no primeiro deploy."""
    return bool((regra or {}).get("ativa", True))


def _fontes_da_campanha(regra):
    """Seleção de fontes, normalizada. Modo desconhecido cai em 'todas': é config lida em
    TODO estágio (o `_popula_workdir` roda até no send), e um valor estranho no documento não
    pode derrubar um envio. A recusa de valor inválido acontece na GRAVAÇÃO."""
    bloco = (regra or {}).get("fontes")
    if not isinstance(bloco, dict):
        return {"modo": "todas", "nomes": []}
    modo = (bloco.get("modo") or "todas").strip().lower() if isinstance(bloco.get("modo"), str) \
        else "todas"
    if modo not in FONTES_MODOS:
        modo = "todas"
    nomes = [n.strip() for n in (bloco.get("nomes") or [])
             if isinstance(n, str) and n.strip()]
    return {"modo": modo, "nomes": nomes}


def _entrega_da_campanha(regra):
    """Alvo de entrega da campanha, só com os quatro campos conhecidos e não vazios. Campo
    vazio é ausência: é assim que o operador volta a herdar o global sem comando de 'limpar'."""
    bloco = (regra or {}).get("entrega")
    if not isinstance(bloco, dict):
        return {}
    return {k: v.strip() for k, v in bloco.items()
            if k in _ENTREGA_CAMPOS and isinstance(v, str) and v.strip()}


def _formato_da_campanha(regra):
    bruto = (regra or {}).get("formato")
    return bruto.strip() if isinstance(bruto, str) else ""


def _perfil_da_campanha(regra):
    """Perfil editorial: as chaves pontilhadas que o merge aplica no newsletter.yaml. A
    validação da lista fechada mora no `_merge_perfil`, que é quem grava."""
    bloco = (regra or {}).get("perfil")
    return dict(bloco) if isinstance(bloco, dict) else {}


# ------------------------------------------------ temas e variedade (PROD-4409)
# Dados editoriais da campanha, no mesmo molde de `fontes` e da curadoria: estado mutável no
# campanhas.json, editado pelo operador sem redeploy. O prompt (score.md) e o HTML continuam
# no Git; o que entra aqui é a LISTA que o prompt lê e os NÚMEROS que o código aplica.
#
# Sem temas, nada muda: o generate só etiqueta, penaliza e limita quando a lista existe. Os
# números da variedade têm default (os do pedido do Patrick, 21/12/2026) mas só valem com tema.
TEMAS_MAX = 30
TEMA_DESCRICAO_MAX = 200
VARIEDADE_PADRAO = {"max_por_edicao": 2, "janela_edicoes": 7, "limite_aparicoes": 2,
                    "penalidade": 15}
_VARIEDADE_FAIXAS = {"max_por_edicao": (1, 5), "janela_edicoes": (0, 60),
                     "limite_aparicoes": (1, 60), "penalidade": (0, 50)}


def _temas_da_campanha(regra):
    """Lista de temas, só com entradas de slug válido. Ausente é lista vazia (desligado)."""
    out = []
    for t in ((regra or {}).get("temas") or []):
        if isinstance(t, dict) and isinstance(t.get("slug"), str) \
                and _SLUG_RE.fullmatch(t["slug"]):
            out.append({"slug": t["slug"], "descricao": str(t.get("descricao") or ""),
                        "por": t.get("por", ""), "em": t.get("em", "")})
    return out


def _variedade_da_campanha(regra):
    """Números da variedade, campo a campo sobre o default. Valor gravado fora da faixa cai
    no default em vez de derrubar a edição: a recusa acontece na GRAVAÇÃO."""
    bloco = (regra or {}).get("variedade")
    out = dict(VARIEDADE_PADRAO)
    if isinstance(bloco, dict):
        for campo, (lo, hi) in _VARIEDADE_FAIXAS.items():
            v = bloco.get(campo)
            if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
                out[campo] = v
    return out


# Regras de pontuação do operador: texto em linguagem natural mais pontos, que entram no
# score.md como a seção "Regras desta campanha". Tetos porque o prompt é de todos: uma regra
# de +80 ou uma lista de 40 regras viram a nota de cabeça para baixo sem ninguém ver de onde.
REGRAS_MAX = 10
REGRA_PONTOS_MAX = 30
REGRA_TEXTO_MAX = 300


def _regras_da_campanha(regra):
    out = []
    for r in ((regra or {}).get("regras_pontuacao") or []):
        if not isinstance(r, dict):
            continue
        texto, pontos = r.get("texto"), r.get("pontos")
        if not isinstance(texto, str) or not texto.strip() or isinstance(pontos, bool) \
                or not isinstance(pontos, int) or not 0 < abs(pontos) <= REGRA_PONTOS_MAX:
            continue
        out.append({"id": str(r.get("id") or ""), "texto": texto, "pontos": pontos,
                    "por": r.get("por", ""), "em": r.get("em", "")})
    return out


def _texto_de_regra(bruto):
    if not isinstance(bruto, str) or not bruto.strip():
        raise EntradaInvalida("regra precisa de texto: o que a notícia tem que ter para valer")
    # Uma linha só: a regra vira item de lista no prompt, e quebra de linha abriria parágrafo
    # (ou título) novo no meio dele.
    texto = " ".join(bruto.split())
    if len(texto) > REGRA_TEXTO_MAX:
        raise EntradaInvalida(f"regra com {len(texto)} caracteres; o teto é {REGRA_TEXTO_MAX}")
    return texto


def _pontos_de_regra(bruto):
    if bruto is None:
        raise EntradaInvalida("regra precisa de pontos (ex.: 10 ou -15)")
    v = _inteiro_na_faixa("pontos", bruto, -REGRA_PONTOS_MAX, REGRA_PONTOS_MAX)
    if v == 0:
        raise EntradaInvalida("pontos 0 não muda nada; para tirar a regra, remova")
    return v


def _aplica_op_regras(alvo, payload, email, now):
    acao = (payload.get("acao") or "").strip().lower() if isinstance(payload.get("acao"), str) \
        else ""
    regras = [r for r in (alvo.get("regras_pontuacao") or []) if isinstance(r, dict)]
    if acao == "add":
        if len(regras) >= REGRAS_MAX:
            raise EntradaInvalida(f"a campanha já tem {REGRAS_MAX} regras, o teto. Remova uma antes.")
        texto = _texto_de_regra(payload.get("texto"))
        pontos = _pontos_de_regra(payload.get("pontos"))
        # O id nunca se reusa: é ele que a edição grava como "regra em vigor", e reusar faria
        # uma edição antiga parecer ter usado a regra nova. O contador mora na campanha.
        seq = max([int(alvo.get("regras_seq") or 0)]
                  + [int(r["id"][1:]) for r in regras
                     if isinstance(r.get("id"), str) and re.fullmatch(r"r\d+", r["id"])]) + 1
        regras.append({"id": f"r{seq}", "texto": texto, "pontos": pontos, "por": email,
                       "em": now})
        alvo["regras_seq"] = seq
    elif acao in ("editar", "remover"):
        rid = payload.get("id")
        if not any(r.get("id") == rid for r in regras):
            raise EntradaInvalida(f"regra {rid!r} não existe nesta campanha. Rode: campanha regras")
        if acao == "remover":
            regras = [r for r in regras if r.get("id") != rid]
        else:
            mudou = {}
            if payload.get("texto") is not None:
                mudou["texto"] = _texto_de_regra(payload.get("texto"))
            if payload.get("pontos") is not None:
                mudou["pontos"] = _pontos_de_regra(payload.get("pontos"))
            if not mudou:
                raise EntradaInvalida("informe o texto novo, os pontos novos ou os dois")
            regras = [{**r, **mudou, "por": email, "em": now} if r.get("id") == rid else r
                      for r in regras]
    else:
        raise EntradaInvalida(f"acao inválida para regras: {acao!r}. Use add, editar ou remover")
    alvo["regras_pontuacao"] = regras


# Bloco de fechamento "Leia também na mK" (pedido 2 do Patrick). O link sai de um catálogo
# JSON público que o time de conteúdo publica; o contrato está na SKILL.md. Desligado por
# padrão: ligar exige a URL do catálogo.
FECHAMENTO_PADRAO = {
    "ligado": False, "titulo": "Leia também na mK", "catalogo_url": "",
    "utm": ("utm_source=newsletter&utm_medium=email&utm_campaign=woow-daily-drops"
            "&utm_content={data}"),
}
FECHAMENTO_JANELA_EDICOES = 7      # o mesmo link não volta antes de 7 edições
CATALOGO_TIPOS = ("artigo", "mkase")
CATALOGO_MAX_BYTES = 2_000_000
_UTM_RE = re.compile(r"[A-Za-z0-9_.~%{}=&+-]{1,300}")


def _fechamento_da_campanha(regra):
    bloco = (regra or {}).get("fechamento")
    out = dict(FECHAMENTO_PADRAO)
    if isinstance(bloco, dict):
        for k in FECHAMENTO_PADRAO:
            v = bloco.get(k)
            if isinstance(v, type(FECHAMENTO_PADRAO[k])):
                out[k] = v
        out["por"], out["em"] = bloco.get("por", ""), bloco.get("em", "")
    return out


def _aplica_op_fechamento(alvo, payload, email, now):
    atual = _fechamento_da_campanha(alvo)
    mudou = False
    if payload.get("catalogo_url") is not None:
        url = payload["catalogo_url"]
        if not isinstance(url, str) or not re.fullmatch(r"https://[^\s]+", url.strip()) \
                or not _url_de_catalogo_aceitavel(url.strip()):
            raise EntradaInvalida(f"catalogo_url inválida: {url!r} (precisa ser https:// com "
                                  f"nome de host público)")
        atual["catalogo_url"] = url.strip()
        mudou = True
    if payload.get("titulo") is not None:
        t = payload["titulo"]
        if not isinstance(t, str) or not t.strip() or len(t.strip()) > 60:
            raise EntradaInvalida("título do bloco precisa ter de 1 a 60 caracteres")
        atual["titulo"] = " ".join(t.split())
        mudou = True
    if payload.get("utm") is not None:
        u = payload["utm"]
        if not isinstance(u, str) or not _UTM_RE.fullmatch(u.strip()):
            raise EntradaInvalida(
                f"modelo de UTM inválido: {u!r} (parâmetros de query sem espaço, até 300; "
                f"{{data}} vira a data da edição)")
        atual["utm"] = u.strip()
        mudou = True
    if payload.get("ligado") is not None:
        if not isinstance(payload["ligado"], bool):
            raise EntradaInvalida(f"'ligado' tem que ser true ou false, não {payload['ligado']!r}")
        atual["ligado"] = payload["ligado"]
        mudou = True
    if not mudou:
        raise EntradaInvalida("informe ao menos um de: ligado, catalogo_url, titulo, utm")
    if atual["ligado"] and not atual["catalogo_url"]:
        raise EntradaInvalida("para ligar o bloco, informe antes a URL do catálogo")
    alvo["fechamento"] = {k: atual[k] for k in FECHAMENTO_PADRAO} | {"por": email, "em": now}


def _valida_catalogo(bruto):
    """Itens do catálogo que cumprem o contrato, e quantos foram descartados. Aceita a lista
    solta ou {"itens": [...]}. Item fora do contrato sai calado da escolha e conta aqui."""
    lista = bruto.get("itens") if isinstance(bruto, dict) else bruto
    if not isinstance(lista, list):
        return [], 0
    ok = []
    for c in lista:
        if (isinstance(c, dict) and isinstance(c.get("titulo"), str) and c["titulo"].strip()
                and isinstance(c.get("url"), str) and c["url"].startswith("https://")
                and c.get("tipo") in CATALOGO_TIPOS and isinstance(c.get("temas"), list)
                and all(isinstance(t, str) for t in c["temas"])):
            ok.append({"titulo": c["titulo"].strip(), "tipo": c["tipo"], "url": c["url"],
                       "temas": [t.strip().lower() for t in c["temas"] if t.strip()]})
    return ok, len(lista) - len(ok)


def _url_de_catalogo_aceitavel(url):
    """https e host público por nome. A URL é do operador e o broker a baixa de dentro do
    Cloud Run: IP literal, localhost e o metadata server ficam de fora, inclusive quando
    chegam por redirecionamento."""
    try:
        partes = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (partes.hostname or "").lower().rstrip(".")
    if partes.scheme != "https" or not host:
        return False
    if host == "localhost" or host.endswith(".internal") or host.endswith(".local"):
        return False
    if re.fullmatch(r"[\d.]+", host) or ":" in host:
        return False
    return True


def _resolve_host(host):
    """IPs do host pelo DNS. Ponto único, trocável no teste."""
    return [info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)]


def _host_resolve_publico(url):
    """True se TODO IP do host é público (is_global). O filtro por nome não basta: um domínio
    qualquer pode apontar para 169.254.169.254 ou para a rede interna. Levanta OSError quando
    o DNS falha, para o chamador separar "não existe" de "recusado"."""
    host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".")
    ips = _resolve_host(host)
    if not ips:
        return False
    for ip in ips:
        try:
            if not ipaddress.ip_address(ip.split("%")[0]).is_global:
                return False
        except ValueError:
            return False
    return True


class _SoRedirecionaParaCatalogoAceitavel(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            publico = _url_de_catalogo_aceitavel(newurl) and _host_resolve_publico(newurl)
        except OSError:
            publico = False
        if not publico:
            raise urllib.error.URLError(f"redirecionamento recusado: {newurl[:120]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _abre_catalogo(req, timeout):
    """Ponto único de rede do catálogo, trocável no teste."""
    return urllib.request.build_opener(_SoRedirecionaParaCatalogoAceitavel).open(
        req, timeout=timeout)


def _carrega_catalogo(url):
    """(itens, erro). NUNCA levanta: catálogo fora do ar ou podre faz o bloco não sair, e a
    edição segue. O motivo vai para o health."""
    if not _url_de_catalogo_aceitavel(url):
        return None, "catalogo_url_recusada"
    try:
        if not _host_resolve_publico(url):
            return None, "catalogo_url_recusada"
    except OSError as exc:
        print(f"[fechamento] catálogo inacessível ({url}): {exc}")
        return None, "catalogo_inacessivel"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "woow-news-broker"})
        with _abre_catalogo(req, timeout=10) as resp:
            corpo = resp.read(CATALOGO_MAX_BYTES + 1)
    except Exception as exc:  # noqa: BLE001
        print(f"[fechamento] catálogo inacessível ({url}): {exc}")
        return None, "catalogo_inacessivel"
    if len(corpo) > CATALOGO_MAX_BYTES:
        return None, "catalogo_grande_demais"
    try:
        doc = json.loads(corpo.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None, "catalogo_ilegivel"
    itens, descartados = _valida_catalogo(doc)
    if descartados:
        print(f"[fechamento] {descartados} item(ns) do catálogo fora do contrato, ignorados")
    if not itens:
        return None, "catalogo_vazio"
    return itens, ""


def _confere_catalogo_estrito(bruto):
    """Itens normalizados, ou EntradaInvalida dizendo o primeiro item fora do contrato. Na
    subida, ao contrário da leitura no generate, nenhum item sai calado: o operador precisa
    saber que a lista publicada é exatamente a que ele mandou."""
    lista = bruto.get("itens") if isinstance(bruto, dict) else bruto
    if not isinstance(lista, list):
        raise EntradaInvalida('o catálogo precisa ser uma lista de itens ou {"itens": [...]}')
    if not lista:
        raise EntradaInvalida("o catálogo está vazio")
    for n, c in enumerate(lista, 1):
        if not isinstance(c, dict):
            raise EntradaInvalida(f"item {n}: precisa ser um objeto com titulo, url, tipo e temas")
        if not isinstance(c.get("titulo"), str) or not c["titulo"].strip():
            raise EntradaInvalida(f"item {n}: titulo vazio ou ausente")
        if not isinstance(c.get("url"), str) or not re.fullmatch(r"https://\S+", c["url"]):
            raise EntradaInvalida(f"item {n}: url precisa começar com https://, sem espaço")
        if c.get("tipo") not in CATALOGO_TIPOS:
            raise EntradaInvalida(f"item {n}: tipo {c.get('tipo')!r} inválido, use "
                                  f"{' ou '.join(sorted(CATALOGO_TIPOS))}")
        temas = c.get("temas")
        if not isinstance(temas, list) or not temas \
                or not all(isinstance(t, str) and t.strip() for t in temas):
            raise EntradaInvalida(f"item {n}: temas precisa ser uma lista com ao menos um tema")
    itens, _ = _valida_catalogo(lista)
    return itens


def _grava_publico(chave, corpo, content_type, cache_control):
    """Grava um objeto no bucket público com a conta do broker. Ponto único, trocável no teste."""
    from google.cloud import storage
    blob = storage.Client().bucket(PUBLIC_BUCKET).blob(chave)
    blob.cache_control = cache_control
    blob.upload_from_string(corpo, content_type=content_type)


def subir_catalogo(payload):
    """Publica o catálogo do bloco "Leia também na mK" que o operador mandou (PROD-4453) em
    catalogo/<campanha>.json e aponta a campanha para ele. Quem opera a News não tem papel no
    GCP; o broker grava. Não liga o bloco: ligar continua sendo `op: fechamento`."""
    payload = payload or {}
    email = payload.get("_email", "")
    sm = _sm()
    doc = get_curadoria(sm)
    slug = _valida_slug(payload["campanha"]) if payload.get("campanha") is not None \
        else doc["default"]
    if slug not in doc["campanhas"]:
        raise EntradaInvalida(f"campanha não encontrada: {slug!r}. Rode: curadoria list")
    itens = _confere_catalogo_estrito(payload.get("catalogo"))
    agora = datetime.now(BRT).isoformat(timespec="seconds")
    # Sem o e-mail de quem subiu: o arquivo é público. O autor fica no `fechamento.por` da
    # campanha, que é privado.
    corpo = json.dumps({"itens": itens, "atualizado_em": agora},
                       ensure_ascii=False, indent=2)
    if len(corpo.encode("utf-8")) > CATALOGO_MAX_BYTES:
        raise EntradaInvalida(f"catálogo grande demais: o limite é {CATALOGO_MAX_BYTES} bytes")
    chave = f"catalogo/{slug}.json"
    # Grava antes de apontar: se o bucket recusar, a campanha fica como estava.
    _grava_publico(chave, corpo, "application/json; charset=utf-8", "no-cache, max-age=0")
    url = f"https://storage.googleapis.com/{PUBLIC_BUCKET}/{chave}"
    set_curadoria({"op": "fechamento", "campanha": slug, "catalogo_url": url, "_email": email})
    temas_cat = sorted({t for i in itens for t in i["temas"]})
    temas_camp = [t["slug"] for t in _temas_da_campanha(get_curadoria(sm)["campanhas"][slug])]
    return {"campanha": slug, "url": url, "itens": len(itens),
            "temas_fora_da_campanha": [t for t in temas_cat if t not in temas_camp]
            if temas_camp else [],
            "temas_sem_link": [t for t in temas_camp if t not in temas_cat],
            "ligado": _fechamento_da_campanha(get_curadoria(sm)["campanhas"][slug])["ligado"]}


def _links_recentes(sm, slug, ate, n):
    """URLs (sem UTM) que o bloco já usou nas últimas `n` edições da campanha antes de `ate`,
    prontas ou enviadas. Lê o estado de cada uma: são no máximo `n` leituras."""
    linhas = [l for l in (sm.get_queue().get("editions") or [])
              if (l.get("campanha") or CAMPANHA_PADRAO) == slug
              and l.get("stage") in ("ready", "sent")
              and re.fullmatch(r"\d{4}-\d{2}-\d{2}", l.get("date") or "")
              and l["date"] < ate]
    linhas.sort(key=lambda l: (l["date"], l.get("edition") or ""))
    out = []
    for l in linhas[-n:]:
        f = sm.get_state(l["edition"]).get("fechamento") or {}
        if f.get("saiu") and f.get("url_base"):
            out.append(f["url_base"])
    return out


def _fechamento_da_edicao(edition, sm=None):
    """O config/fechamento.json do generate. Desligado devolve {"ligado": False} sem baixar
    nada. NUNCA levanta."""
    try:
        sm = sm or _sm()
        st = sm.get_state(edition)
        slug, regra, _ = _regra(sm, campanha_da_edicao(st, edition))
        cfg = _fechamento_da_campanha(regra)
        if not cfg["ligado"] or not cfg["catalogo_url"]:
            return {"ligado": False}
        data = st.get("date") or _resolve_edition_date(edition)
        itens, erro = _carrega_catalogo(cfg["catalogo_url"])
        return {"ligado": True, "titulo": cfg["titulo"], "utm": cfg["utm"], "data": data,
                "catalogo": itens, "erro": erro,
                "links_recentes": _links_recentes(sm, slug, data, FECHAMENTO_JANELA_EDICOES)}
    except Exception as exc:  # noqa: BLE001
        print(f"[fechamento] não montei o bloco de {edition}: {exc}")
        return {"ligado": False}


def _escreve_fechamento(wd, edition, sm):
    """Grava o config/fechamento.json. Falha aqui não pode custar a edição: sem o arquivo, o
    generate lê o bloco como desligado."""
    try:
        destino = wd / "config" / "fechamento.json"
        destino.parent.mkdir(parents=True, exist_ok=True)
        destino.write_text(json.dumps(_fechamento_da_edicao(edition, sm), ensure_ascii=False),
                           encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[fechamento] não gravei o arquivo do bloco de {edition}: {exc}")


def _inteiro_na_faixa(campo, bruto, lo, hi):
    if isinstance(bruto, bool) or (isinstance(bruto, float) and not bruto.is_integer()):
        raise EntradaInvalida(f"{campo!r} tem que ser inteiro, não {bruto!r}")
    try:
        v = int(bruto)
    except (TypeError, ValueError, OverflowError):
        raise EntradaInvalida(f"{campo!r} inválido: {bruto!r} (esperava um inteiro)")
    if not lo <= v <= hi:
        raise EntradaInvalida(f"{campo!r} fora de faixa: {v} (use de {lo} a {hi})")
    return v


def _aplica_op_temas(alvo, payload, email, now):
    acao = (payload.get("acao") or "").strip().lower() if isinstance(payload.get("acao"), str) \
        else ""
    bruto = payload.get("slug")
    if not isinstance(bruto, str) or not _SLUG_RE.fullmatch(bruto.strip().lower()):
        raise EntradaInvalida(
            f"slug de tema inválido: {bruto!r} (use minúsculas, números e hífen, até 40; "
            f"ex.: agentic-commerce)")
    slug = bruto.strip().lower()
    temas = [t for t in ((alvo.get("temas") or [])) if isinstance(t, dict)]
    if acao == "add":
        desc = payload.get("descricao")
        if not isinstance(desc, str) or not desc.strip():
            raise EntradaInvalida(
                "tema precisa de descrição: é ela que o modelo lê para escolher o tema")
        desc = " ".join(desc.split())
        if len(desc) > TEMA_DESCRICAO_MAX:
            raise EntradaInvalida(f"descrição com {len(desc)} caracteres; o teto é "
                                  f"{TEMA_DESCRICAO_MAX}")
        existente = next((t for t in temas if t.get("slug") == slug), None)
        if existente is None and len(temas) >= TEMAS_MAX:
            raise EntradaInvalida(f"a campanha já tem {TEMAS_MAX} temas, o teto. Remova um antes.")
        entrada = {"slug": slug, "descricao": desc, "por": email, "em": now}
        if existente is not None:
            temas = [entrada if t.get("slug") == slug else t for t in temas]
        else:
            temas.append(entrada)
    elif acao == "remover":
        if not any(t.get("slug") == slug for t in temas):
            raise EntradaInvalida(f"tema {slug!r} não está na lista desta campanha")
        temas = [t for t in temas if t.get("slug") != slug]
    else:
        raise EntradaInvalida(f"acao inválida para temas: {acao!r}. Use add ou remover")
    alvo["temas"] = temas


def _aplica_op_variedade(alvo, payload):
    atual = dict((alvo.get("variedade") or {})) if isinstance(alvo.get("variedade"), dict) \
        else {}
    mudou = False
    for campo, (lo, hi) in _VARIEDADE_FAIXAS.items():
        if payload.get(campo) is None:
            continue
        atual[campo] = _inteiro_na_faixa(campo, payload[campo], lo, hi)
        mudou = True
    if not mudou:
        raise EntradaInvalida(
            "informe ao menos um de: max_por_edicao, janela_edicoes, limite_aparicoes, "
            "penalidade")
    alvo["variedade"] = atual


def _valida_slug(slug):
    if slug is not None and not isinstance(slug, str):
        # payload de operador vem de JSON: número ou lista aqui viraria AttributeError cru,
        # e o handler devolveria 502 "broker quebrado" para um erro de digitação.
        raise EntradaInvalida(f"slug de campanha inválido: {slug!r} (esperava texto)")
    s = (slug or "").strip().lower()
    if not _SLUG_RE.fullmatch(s):
        raise EntradaInvalida(
            f"slug de campanha inválido: {slug!r} (use minúsculas, números e hífen, até 40; "
            f"não pode terminar em hífen)")
    # Slug e data não podem ser o mesmo namespace. `2026-09-15` casa com o _SLUG_RE, e uma
    # campanha batizada assim tornaria o id `2026-09-15--2026-09-15` ambíguo à vista e faria
    # `split_edition_id` de um id nu (`2026-09-15`) responder pela campanha errada. A
    # separação é feita onde a campanha NASCE, não no parse do id: lá o custo é uma mensagem
    # de erro, aqui seria uma regra que ninguém consegue ler.
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise EntradaInvalida(
            f"slug de campanha inválido: {slug!r} (tem forma de data, e data é a outra "
            f"metade do id da edição)")
    return s


# O id da edição vira nome de blob (`editions/<id>.state.json`), segmento de path
# (`nl/hist/<id>/<stamp>.html`) e PADRÃO DE GLOB (`_persist_content`). Até a v1.7.0 ele nascia
# de código; a v1.8.0 o põe na mão do operador, então ele ganha régua própria.
#
# A régua é deliberadamente PERMISSIVA: recusa o que é perigoso, não o que é estranho. As 9
# chaves não-data que já existem em produção (`2026-wNN`, `webinar-*`, `teste-remetente-*`)
# e as fixtures da suíte (`camp-x`, `e`, `no-lk`, `2026-09-08-b`) continuam valendo.
_EDITION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def _valida_campanha_existente(sm, campanha):
    """Slug de campanha que EXISTE no cadastro. Omitido, a padrão.

    Fail-loud, não fail-open: agendar uma campanha que não existe é erro de digitação, e um
    fail-open aqui criaria `schedules/<typo>.json` que nenhum tick jamais leria."""
    if campanha is None or str(campanha).strip() == "":
        return CAMPANHA_PADRAO
    slug = _valida_slug(campanha)
    if slug not in get_curadoria(sm)["campanhas"]:
        raise EntradaInvalida(
            f"campanha não encontrada: {slug!r}. Crie antes: curadoria criar --campanha {slug}")
    return slug


def _valida_edition_id(edition):
    """Recusa id que viraria caminho, glob ou travessia. Devolve o id como veio.

    Os três modos de falha, medidos: `a/b` grava `editions/a/b.state.json` e o
    `GcsStore.list_editions`, que faz `blob.name.split("/")[-1]`, devolve `b` — a edição some
    da fila com o state existindo no bucket; `e*` e `e[1]` entram cru no
    `glob(f"{edition}*")` do `_persist_content` e casam o conjunto errado, sem exceção e sem
    log, e o estágio seguinte falha como se o arquivo nunca tivesse sido gerado; e espaço em
    branco faz a edição sumir de toda tela que casa por regex."""
    if not isinstance(edition, str) or not edition.strip():
        raise EntradaInvalida("campo 'edition' obrigatório")
    if not _EDITION_ID_RE.fullmatch(edition):
        raise EntradaInvalida(
            f"id de edição inválido: {edition!r} (use letras, números, ponto, hífen e "
            f"sublinhado, começando por letra ou número, até 80)")
    return edition


def _valida_entrega(payload, regra):
    """Merge dos campos de entrega PRESENTES no payload sobre o que já está gravado.

    Campo ausente é herança (não mexe); campo presente e vazio é limpeza explícita, que é
    como o operador volta a herdar o global sem precisar de um comando de "limpar". Sem essa
    distinção, um `set-list` sem `--from-email` apagaria o remetente da campanha em silêncio
    e o envio seguinte sairia de outro endereço."""
    atual = dict(_entrega_da_campanha(regra))
    for campo in _ENTREGA_CAMPOS:
        if campo not in payload:
            continue
        bruto = payload.get(campo)
        if bruto is None or (isinstance(bruto, str) and not bruto.strip()):
            atual.pop(campo, None)
            continue
        if not isinstance(bruto, str):
            raise EntradaInvalida(f"campo {campo!r} inválido: {bruto!r} (esperava texto)")
        valor = bruto.strip()
        if campo == "from_email" and "@" not in valor:
            raise EntradaInvalida(f"'from_email' inválido: {valor!r} (esperava um e-mail)")
        atual[campo] = valor
    return atual


def _edicoes_da_campanha(sm, campanha):
    """Ids de edição que pertencem a uma campanha, pela fila.

    Pela fila e não varrendo o bucket: `_rebuild_queue` já resolveu a campanha de cada state,
    com a retrocompat do campo ausente dentro. Listar states de novo aqui duplicaria essa
    regra, que é exatamente o que `campanha_da_edicao` existe para impedir.

    LEVANTA se não conseguir ler: quem chama é a guarda do `remover`, e ali um fail-open
    apagaria a regra de uma campanha que tem edição gravada — o oposto do que a guarda quer.
    Quem só quer mostrar o número (o `campanha status`) trata a exceção no ponto de uso."""
    return sorted(l.get("edition") for l in (sm.get_queue().get("editions") or [])
                  if (l.get("campanha") or CAMPANHA_PADRAO) == campanha and l.get("edition"))


def get_curadoria(sm=None):
    """Regra de curadoria por campanha. A campanha padrão nasce sozinha na primeira leitura,
    para não existir estado 'sem regra' que o resto do código tenha de adivinhar."""
    sm = sm or _sm()
    doc = _read_state_json(sm, CAMPANHAS_KEY, {})
    if not isinstance(doc, dict):
        doc = {}
    campanhas = doc.get("campanhas")
    if not isinstance(campanhas, dict):
        campanhas = {}
    default = doc.get("default") or CAMPANHA_PADRAO
    if default not in campanhas:
        campanhas[default] = _campanha_nova(nome="WooW! Daily Drops" if default == CAMPANHA_PADRAO else default)
    return {"default": default, "campanhas": campanhas}


def _regra(sm, campanha=None, estrito=False):
    """Regra em vigor para uma campanha.

    No caminho da PESQUISA, campanha desconhecida cai na regra da padrão em vez de levantar:
    não conhecer a campanha não pode virar edição sem newsletter. Nos RELATÓRIOS, `estrito`
    recusa: lá o silêncio é pior, porque `?campanha=daily-drop` (typo de uma letra) devolveria
    200 com zero links e o operador não distinguiria erro de digitação de memória vazia."""
    doc = get_curadoria(sm)
    # `if campanha` (e não `is not None`) mandava campo falsy para a campanha padrão em
    # silêncio, o mesmo buraco do set_curadoria.
    slug = _valida_slug(campanha) if campanha is not None else doc["default"]
    regra = doc["campanhas"].get(slug)
    if regra is None:
        if estrito:
            raise EntradaInvalida(
                f"campanha não encontrada: {slug!r}. Rode: curadoria list")
        regra = doc["campanhas"][doc["default"]]
    return slug, regra, doc


def set_curadoria(payload):
    """Edita campanhas.json. Ação de operador, sem redeploy — mesmo padrão de set_sources.
    op: criar | janela | titulo | bloquear | liberar | remover."""
    payload = payload or {}
    op = (payload.get("op") or "").strip().lower()
    if op not in _CURADORIA_OPS:
        raise EntradaInvalida(f"op inválida: {op!r}. Use uma de: {', '.join(_CURADORIA_OPS)}")
    email = payload.get("_email", "")
    now = datetime.now(BRT).isoformat(timespec="seconds")
    sm = _sm()
    doc = get_curadoria(sm)
    campanhas = {k: dict(v) for k, v in doc["campanhas"].items()}
    # `or` aqui era um buraco: campo PRESENTE e falsy (0, [], {}, False, "") passava por cima
    # do guard de tipo e caía calado na campanha padrão. `{"op":"bloquear","campanha":0}`
    # respondia 200 dizendo "daily-drops" e gravava o veto na newsletter de produção, com o
    # operador convicto de ter vetado na campanha de teste. Ausente é herança; presente e
    # errado é erro de digitação, e erro de digitação não escolhe alvo por omissão.
    slug = _valida_slug(payload["campanha"]) if payload.get("campanha") is not None \
        else doc["default"]

    if op == "criar":
        if slug in campanhas:
            raise EntradaInvalida(f"campanha {slug!r} já existe. Rode: curadoria list")
        base = payload.get("copiar_de")
        if base:
            base = _valida_slug(base)
            if base not in campanhas:
                raise EntradaInvalida(f"campanha de origem não encontrada: {base!r}")
            nova = {**campanhas[base], "bloqueados": [], "liberados": []}
            nova["nome"] = payload.get("nome") or slug
        else:
            nova = _campanha_nova(payload.get("nome") or slug, email)
        nova["set_by"], nova["set_at"] = email, now
        campanhas[slug] = nova
    else:
        if slug not in campanhas:
            raise EntradaInvalida(f"campanha não encontrada: {slug!r}. Rode: curadoria list")
        alvo = campanhas[slug]
        if op == "janela":
            bruto = payload.get("janela_dias")
            # Duas guardas, redundantes de propósito, e cada uma sozinha resolve o `inf`
            # (medido): a de float dá a mensagem precisa e é a única que pega o fracionário;
            # o `OverflowError` na tupla é o cinto, e está lá porque ele NÃO é subclasse de
            # ValueError e `1e999` é número JSON válido que o parser devolve como inf. Sem
            # nenhuma das duas, erro de digitação virava 502 "broker quebrado". E float
            # fracionário era truncado calado (7.9 gravava 7), o que é pior que recusar: a
            # regra em vigor passava a divergir do que o operador digitou, sem aviso.
            if isinstance(bruto, float) and not bruto.is_integer():
                raise EntradaInvalida(
                    f"'janela_dias' tem que ser inteiro de dias, não {bruto!r}")
            try:
                janela = int(bruto)
            except (TypeError, ValueError, OverflowError):
                raise EntradaInvalida("campo 'janela_dias' obrigatório (inteiro de dias; 0 desliga)")
            if janela < 0 or janela > 3650:
                raise EntradaInvalida(f"janela_dias fora de faixa: {janela} (use de 0 a 3650)")
            alvo["janela_dias"] = janela
        elif op == "titulo":
            bruto = payload.get("titulo_modo")
            if bruto is not None and not isinstance(bruto, str):
                raise EntradaInvalida(f"'titulo_modo' inválido: {bruto!r} (esperava texto)")
            modo = (bruto or "").strip().lower()
            if modo not in TITULO_MODOS:
                raise EntradaInvalida(
                    f"titulo_modo inválido: {modo!r}. Use um de: {', '.join(TITULO_MODOS)}")
            alvo["titulo_modo"] = modo
        elif op in ("bloquear", "liberar"):
            link = _validate_url(payload.get("link"))
            lista = "bloqueados" if op == "bloquear" else "liberados"
            outra = "liberados" if op == "bloquear" else "bloqueados"
            atual = [e for e in (alvo.get(lista) or []) if e.get("link") != link]
            entrada = {"link": link, "por": email, "em": now}
            if op == "bloquear":
                entrada["motivo"] = payload.get("motivo", "") or ""
            alvo[lista] = atual + [entrada]
            # sair de uma lista ao entrar na outra: guardar o mesmo link nas duas deixaria o
            # resultado dependendo da ordem de aplicação, que é onde o operador se perde.
            alvo[outra] = [e for e in (alvo.get(outra) or []) if e.get("link") != link]
        elif op == "fontes":
            bruto = payload.get("modo")
            modo = bruto.strip().lower() if isinstance(bruto, str) and bruto.strip() else "todas"
            modo, nomes = _valida_selecao_de_fontes(sm, modo, payload.get("nomes"))
            alvo["fontes"] = {"modo": modo, "nomes": nomes}
        elif op == "entrega":
            alvo["entrega"] = _valida_entrega(payload, alvo)
        elif op == "formato":
            bruto = payload.get("formato")
            if bruto is not None and not isinstance(bruto, str):
                raise EntradaInvalida(f"'formato' inválido: {bruto!r} (esperava texto)")
            nome = (bruto or "").strip()
            disponiveis = _formatos()
            if nome and nome not in disponiveis:
                raise EntradaInvalida(
                    f"formato não encontrado: {nome!r}. Disponíveis: "
                    f"{', '.join(sorted(disponiveis))}. Formato novo é PR de dev: o par "
                    f"prompt+template é código com marca dentro.")
            alvo["formato"] = nome
        elif op == "temas":
            _aplica_op_temas(alvo, payload, email, now)
        elif op == "variedade":
            _aplica_op_variedade(alvo, payload)
        elif op == "regras":
            _aplica_op_regras(alvo, payload, email, now)
        elif op == "fechamento":
            _aplica_op_fechamento(alvo, payload, email, now)
        elif op in ("ativar", "desativar"):
            if op == "desativar" and slug == doc["default"]:
                # `ativa: false` na padrão também bloquearia `create-campaign` do id nu, que
                # é a operação manual do dia a dia, e o motivo ficaria longe do sintoma.
                raise EntradaInvalida(
                    f"{slug!r} é a campanha padrão e não se desativa: isso bloquearia também "
                    f"a criação manual de edição pelo id nu. Para pausar o envio, rode: "
                    f"schedule off")
            alvo["ativa"] = (op == "ativar")
        elif op == "remover":
            if slug == doc["default"]:
                # A v1.7.0 dizia "troque a padrão antes", prometendo um comando que não
                # existe e que a decisão 10 põe fora de escopo: trocar a padrão reescreveria
                # o significado de 35+ chaves de edição já gravadas, de uma vez.
                raise EntradaInvalida(
                    f"{slug!r} é a campanha padrão e não pode ser removida. Trocar a campanha "
                    f"padrão não existe como operação. Para tirá-la do ar: schedule off")
            usadas = _edicoes_da_campanha(sm, slug)
            if usadas:
                # Decisão 11: apagar a regra deixaria `publicados/<slug>.json` e os states
                # órfãos, e o rebuild os traria de volta como campanha desconhecida.
                mostra = ", ".join(usadas[:3]) + (" e outras" if len(usadas) > 3 else "")
                raise EntradaInvalida(
                    f"{slug!r} já tem edição gravada ({mostra}) e não pode ser removida: a "
                    f"memória e os states ficariam órfãos. Use: campanha desativar "
                    f"--campanha {slug}")
            campanhas.pop(slug)
            _neutraliza_schedule(sm, slug)
        alvo["set_by"], alvo["set_at"] = email, now

    novo = {"default": doc["default"], "campanhas": campanhas}
    sm.store.write(CAMPANHAS_KEY, json.dumps(novo, ensure_ascii=False, indent=2))
    # Relê antes de responder. `campanhas.json` é read-modify-write sem trava: dois
    # operadores bloqueando links diferentes no mesmo instante perdem um dos bloqueios, e
    # respondendo pelo dicionário LOCAL os dois recebiam 200 com o próprio veto listado.
    # A corrida continua existindo (ver a issue de estado concorrente); o que não pode
    # continuar existindo é confirmação escrita de um veto que não ficou gravado.
    gravado = get_curadoria(sm)
    aviso = None
    if op in ("bloquear", "liberar"):
        lista = "bloqueados" if op == "bloquear" else "liberados"
        vigente = (gravado["campanhas"].get(slug) or {}).get(lista) or []
        if not any(e.get("link") == payload.get("link") for e in vigente):
            aviso = ("ATENÇÃO: a gravação não ficou. Outra escrita concorrente em "
                     f"{slug!r} sobrescreveu esta. Rode o comando de novo e confira em "
                     "`curadoria status`.")
    out = {"op": op, "campanha": slug, "default": gravado["default"],
           "campanhas": gravado["campanhas"], "set_by": email, "set_at": now}
    if aviso:
        out["aviso_gravacao"] = aviso
    return out


def get_campanha_status(payload=None, sm=None):
    """O raio-X de UMA campanha: os cinco eixos de config juntos, mais agenda e memória.

    É a mitigação da superfície que a v1.8.0 cria. Cinco eixos de config por campanha só são
    operáveis se existir uma tela que mostre os cinco lado a lado: sem ela, "por que esta
    edição saiu assim?" vira uma caça a cinco documentos diferentes, e o operador desiste
    antes de achar.

    `estrito=True`: aqui campanha desconhecida LEVANTA. É relatório, e um `?campanha=daily-drop`
    (typo de uma letra) devolveria 200 com tudo zerado — o operador não distinguiria erro de
    digitação de campanha vazia, que é a diferença entre "está tudo certo" e "não é isso que
    você está olhando"."""
    payload = payload or {}
    sm = sm or _sm()
    slug, regra, doc = _regra(sm, payload.get("campanha"), estrito=True)
    hoje = datetime.now(BRT).strftime("%Y-%m-%d")
    referencia = edition_id(slug, hoje)

    sel = _fontes_da_campanha(regra)
    cadastro = {_norm_name(f.get("source")): f for f in get_sources(sm)["feeds"]}
    entram = [f["source"] for f in _effective_feeds(sm, slug)]
    # Nome selecionado que não entra mais: ou saiu do cadastro, ou foi desativado
    # globalmente. Vira AVISO e não erro — o cadastro é global e desativar uma fonte não
    # pode quebrar a config de outra campanha. Mas some da pesquisa, e some em silêncio se
    # ninguém contar aqui.
    avisos = []
    for nome in sel["nomes"]:
        f = cadastro.get(_norm_name(nome))
        if f is None:
            avisos.append(f"{nome!r} não está mais no cadastro de fontes")
        elif not f.get("enabled", True):
            avisos.append(f"{nome!r} está desativada no cadastro global")

    try:
        edicoes = _edicoes_da_campanha(sm, slug)
    except Exception as exc:  # noqa: BLE001 — relatório não cai por causa da fila
        print(f"[campanha] não listei as edições de {slug!r}: {exc}")
        edicoes = []
    ultimas, custo = [], 0.0
    for ed in edicoes[-5:]:
        st = sm.get_state(ed)
        ultimas.append({"edition": ed, "date": data_da_edicao(ed, st),
                        "stage": st.get("stage", "empty"), "subject": st.get("subject", "")})
        custo += float((st.get("cost") or {}).get("total_brl") or 0)

    try:
        agenda = get_schedule(sm, slug)
    except Exception as exc:  # noqa: BLE001 — blob de agenda podre não cega o resto da tela
        agenda = {"erro": str(exc)[:200]}
    mem = sm.get_publicados(slug)
    formato = _formato_da_campanha(regra) or FORMATO_PADRAO
    return {
        "campanha": slug, "nome": regra.get("nome") or slug, "padrao": slug == doc["default"],
        "ativa": _campanha_ativa(regra),
        "regra": {"janela_dias": regra.get("janela_dias"),
                  "titulo_modo": regra.get("titulo_modo") or "relatorio",
                  "bloqueados": len(regra.get("bloqueados") or []),
                  "liberados": len(regra.get("liberados") or [])},
        "fontes": {"modo": sel["modo"], "selecionadas": sel["nomes"],
                   "entram": entram, "avisos": avisos},
        "entrega": resolve_entrega(sm, referencia, {}, slug),
        "formato": {"nome": formato, **(_formatos().get(formato) or {})},
        "perfil": _perfil_da_campanha(regra),
        "agenda": agenda,
        "temas": [{"slug": t["slug"], "descricao": t["descricao"]}
                  for t in _temas_da_campanha(regra)],
        "variedade": _variedade_da_campanha(regra),
        "regras": _regras_da_campanha(regra),
        "fechamento": _fechamento_da_campanha(regra),
        "memoria": {"links": len(mem.get("links") or []), "edicoes": mem.get("edicoes", 0)},
        "edicoes": {"total": len(edicoes), "ultimas": ultimas,
                    "custo_brl_ultimas": round(custo, 4)},
        "edicao_referencia": referencia,
        "set_by": regra.get("set_by", ""), "set_at": regra.get("set_at", ""),
    }


def get_curadoria_report(payload=None, sm=None):
    """O que o `curadoria list` mostra: a regra de cada campanha e o tamanho da memória."""
    sm = sm or _sm()
    doc = get_curadoria(sm)
    out = {}
    for slug, regra in doc["campanhas"].items():
        mem = sm.get_publicados(slug)
        # Os quatro campos novos passam pelos acessores mesmo quando estão gravados: é o que
        # faz a tela mostrar a mesma coisa para campanha da v1.7.0 (sem os campos) e para
        # campanha nova, em vez de uma linha vazia para a que está em produção hoje.
        out[slug] = {**regra,
                     "ativa": _campanha_ativa(regra),
                     "fontes": _fontes_da_campanha(regra),
                     "entrega": _entrega_da_campanha(regra),
                     "formato": _formato_da_campanha(regra) or FORMATO_PADRAO,
                     "memoria_links": len(mem.get("links") or []),
                     "memoria_edicoes": mem.get("edicoes", 0)}
    return {"default": doc["default"], "campanhas": out}


# ------------------------------------------------------- memória do que já foi publicado
def _write_publicados_json(path, doc):
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _memoria_publicados(edition, sm=None):
    """Memória a injetar no workdir da edição: já recortada pela campanha e pela janela.

    NUNCA levanta. `_workdir` roda em TODO estágio, `send` incluído, e um índice podre não
    pode derrubar um envio de newsletter — mesmo raciocínio do fallback de sources.json."""
    vazio = {"campanha": CAMPANHA_PADRAO, "janela_dias": 0, "links": [], "liberados": [],
             "titulo_modo": "relatorio", "aviso_ready": 0}
    try:
        sm = sm or _sm()
        st = sm.get_state(edition)
        slug = campanha_da_edicao(st, edition)
        slug, regra, _ = _regra(sm, slug)
        janela = int(regra.get("janela_dias", _janela_padrao()))
        # NÃO trocar por `data_da_edicao`: aqui o último degrau precisa ser hoje-BRT, e não o
        # id cru. `ate` vai para `datetime.fromisoformat` logo abaixo, e chave legada sem
        # `date` no state (`2026-w37`) levantaria ValueError. O id composto já é resolvido
        # dentro do `_resolve_edition_date` desde a v1.8.0.
        ate = st.get("date") or _resolve_edition_date(edition)
        links = []
        if janela > 0:
            corte = (datetime.fromisoformat(ate) - timedelta(days=janela)).strftime("%Y-%m-%d")
            for e in (sm.get_publicados(slug).get("links") or []):
                d = e.get("date") or e.get("edition") or ""
                # A comparação abaixo é de STRING, então entrada cuja data não é data mente
                # sobre a ordem. Edição legada de chave semanal grava `date: "2026-w25"`, e
                # `"2026-w25"` fica acima de qualquer `"2026-0x-xx"`: o link ficava solto por
                # todo o ano corrente e passava a BARRAR nos primeiros dias do ano seguinte,
                # com a matéria muito fora da janela configurada. Barrar pauta legítima é o
                # pior lado dos dois, porque a edição encolhe e o generate falha no piso de
                # 3 blocos. Data que não é data simplesmente não entra na memória.
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                    continue
                # `< ate` estrito: exclui a própria edição (rerodar research numa edição já
                # enviada não pode barrar os links dela mesma) e as posteriores (rodar uma
                # edição antiga hoje não pode ser barrado pelo que veio depois dela).
                if corte <= d < ate:
                    links.append(e)
        bloqueados = {b.get("link") for b in (regra.get("bloqueados") or []) if b.get("link")}
        # Bloqueio é veto explícito do operador, não memória: vale mesmo com a janela em 0.
        links += [{"link": b, "edition": "bloqueado", "date": "", "campo": "",
                   "source": "bloqueio manual", "titulo": ""} for b in bloqueados]
        # `liberados` NÃO é filtrado aqui. Quem guarda pode guardar link cru; quem COMPARA
        # tem que normalizar, e a régua (`canonical_url`) mora no research. Filtrar por
        # igualdade de string neste ponto fazia o operador que digita a URL como vê no site
        # não liberar nada: a memória guarda o link publicado, com `www.`, barra final e
        # `utm_source`, e nada avisava que o comando não teve efeito.
        liberados = [l.get("link") for l in (regra.get("liberados") or []) if l.get("link")]
        ready = 0
        for linha in (sm.get_queue().get("editions") or []):
            if (linha.get("stage") == "ready" and linha.get("campanha", CAMPANHA_PADRAO) == slug
                    and (linha.get("date") or "") < ate):
                ready += 1
        return {"campanha": slug, "janela_dias": janela, "links": links,
                "liberados": liberados,
                "titulo_modo": regra.get("titulo_modo") or "relatorio",
                "aviso_ready": ready}
    except Exception as exc:  # noqa: BLE001
        print(f"[publicados] não montei a memória de {edition}: {exc}")
        return vazio


def _historico_temas(sm, slug, ate, n):
    """Temas das últimas `n` edições ENVIADAS da campanha, anteriores a `ate`, mais antiga
    primeiro. Sai do índice de publicados, a mesma fonte do relatório, então a variedade e o
    `campanha temas --relatorio` não podem discordar. Nota sem tema (edição de antes desta
    versão) vira "", que não conta aparição de tema nenhum."""
    if n <= 0:
        return []
    por_ed = {}
    for e in (sm.get_publicados(slug).get("links") or []):
        ed = e.get("edition") or ""
        d = e.get("date") or ""
        if not ed or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) or d >= ate:
            continue
        por_ed.setdefault((d, ed), []).append(e.get("tema") or "")
    ultimas = sorted(por_ed)[-n:]
    return [{"edition": ed, "date": d, "temas": por_ed[(d, ed)]} for d, ed in ultimas]


def _editorial_da_edicao(edition, sm=None):
    """O config/editorial.json da edição: temas, variedade e histórico da campanha dela.

    NUNCA levanta, pelo mesmo motivo de `_memoria_publicados`: roda em todo estágio, envio
    incluído. Falha devolve {}, que o generate lê como campanha sem temas (o de antes)."""
    try:
        sm = sm or _sm()
        st = sm.get_state(edition)
        slug, regra, _ = _regra(sm, campanha_da_edicao(st, edition))
        temas = _temas_da_campanha(regra)
        variedade = _variedade_da_campanha(regra)
        ate = st.get("date") or _resolve_edition_date(edition)
        hist = _historico_temas(sm, slug, ate, variedade["janela_edicoes"]) if temas else []
        return {"campanha": slug,
                "temas": [{"slug": t["slug"], "descricao": t["descricao"]} for t in temas],
                "variedade": variedade, "historico_temas": hist,
                "regras": [{"id": r["id"], "texto": r["texto"], "pontos": r["pontos"]}
                           for r in _regras_da_campanha(regra)]}
    except Exception as exc:  # noqa: BLE001
        print(f"[editorial] não montei os dados editoriais de {edition}: {exc}")
        return {}


TEMAS_LIMITE_PCT = 30  # a meta do Patrick: nenhum tema acima de 30% das notas
SEM_TEMA = "sem tema"


def get_temas_report(payload=None, sm=None):
    """Contagem de temas por semana (segunda a domingo), com o percentual de cada um.

    Lê o índice de publicados, que é onde o tema de cada nota enviada fica gravado. `sem
    tema` aparece na contagem e no percentual, mas nunca em `acima_do_limite`: é ausência de
    dado (edição de antes desta versão, ou nota que o modelo não classificou), não um tema."""
    payload = payload or {}
    sm = sm or _sm()
    slug, _regra_, _doc = _regra(sm, payload.get("campanha"), estrito=True)
    bruto = payload.get("semanas")
    semanas = 4 if bruto in (None, "") else _inteiro_na_faixa("semanas", bruto, 1, 52)
    hoje = payload.get("hoje") or datetime.now(BRT).strftime("%Y-%m-%d")
    try:
        datetime.strptime(hoje, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise EntradaInvalida(f"'hoje' inválido: {hoje!r} (esperava YYYY-MM-DD)")
    seg_hoje = datetime.fromisoformat(hoje) - timedelta(days=datetime.fromisoformat(hoje).weekday())
    inicios = [(seg_hoje - timedelta(weeks=k)).strftime("%Y-%m-%d")
               for k in range(semanas - 1, -1, -1)]
    por_semana = {i: {"notas": 0, "edicoes": set(), "temas": {}} for i in inicios}
    for e in (sm.get_publicados(slug).get("links") or []):
        d = e.get("date") or ""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
            continue
        dt = datetime.fromisoformat(d)
        ini = (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")
        if ini not in por_semana:
            continue
        s = por_semana[ini]
        tema = e.get("tema") or SEM_TEMA
        s["notas"] += 1
        s["edicoes"].add(e.get("edition"))
        s["temas"][tema] = s["temas"].get(tema, 0) + 1
    out = []
    for ini in inicios:
        s = por_semana[ini]
        fim = (datetime.fromisoformat(ini) + timedelta(days=6)).strftime("%Y-%m-%d")
        temas = {t: {"notas": n, "pct": round(100.0 * n / s["notas"], 1)}
                 for t, n in sorted(s["temas"].items(), key=lambda kv: (-kv[1], kv[0]))}
        acima = [t for t, v in temas.items() if t != SEM_TEMA and v["pct"] > TEMAS_LIMITE_PCT]
        out.append({"inicio": ini, "fim": fim, "notas": s["notas"],
                    "edicoes": len(s["edicoes"]), "temas": temas,
                    "acima_do_limite": acima})
    return {"campanha": slug, "limite_pct": TEMAS_LIMITE_PCT, "semanas": out}


def _valida_dias(bruto):
    """`dias` vem da query string, então chega sempre como texto e pode ser qualquer coisa.
    Sem guarda, `int("abc")` e `timedelta(days=999999999)` viram 502 "broker quebrado" para
    o que é erro de digitação do operador."""
    if bruto in (None, ""):
        return None
    if isinstance(bruto, float) and not bruto.is_integer():
        raise EntradaInvalida(f"'dias' tem que ser inteiro, não {bruto!r}")
    try:
        dias = int(bruto)
    except (TypeError, ValueError, OverflowError):
        raise EntradaInvalida(f"'dias' inválido: {bruto!r} (esperava um número de dias)")
    # 0 é "sem recorte", que é o que o CLI já quis dizer com `--dias 0` e o que ele imprime.
    # Recusar aqui fazia o broker discordar do próprio cliente oficial e devolver 400 para um
    # comando que o operador podia digitar.
    if dias == 0:
        return None
    if dias < 0 or dias > 3650:
        raise EntradaInvalida(f"'dias' fora de faixa: {dias} (use de 0 a 3650)")
    return dias


def get_publicados_report(payload=None, sm=None):
    """O histórico legível: o que já saiu naquela campanha, mais novo primeiro."""
    payload = payload or {}
    sm = sm or _sm()
    slug, regra, doc = _regra(sm, payload.get("campanha"), estrito=True)
    mem = sm.get_publicados(slug)
    links = list(mem.get("links") or [])
    dias = _valida_dias(payload.get("dias"))

    def _data(e):
        """Data comparável da entrada, ou "" quando ela não tem data nenhuma.

        A mesma régua que `_memoria_publicados` aplica no recorte da janela, INCLUSIVE o
        `fullmatch` — que era o que faltava aqui. O filtro e a ordenação usavam
        `date or edition` cru, e a comparação é de STRING: com id composto,
        `"woow-..." > "2026-..."`; com chave semanal legada, `"2026-w25" >= "2026-09-03"`
        também é verdadeiro. Nos dois casos a entrada ficava no topo do histórico para sempre
        e `--dias 7` nunca a cortava.

        O "" não some do histórico: ele ordena por ÚLTIMO (a lista é decrescente) e só fica
        de fora quando o operador pede uma janela explícita — que é a leitura honesta de
        "os últimos N dias" para uma entrada sem data."""
        d = data_da_edicao(e.get("edition") or "", {"date": e.get("date")})
        return d if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d or "") else ""

    if dias:
        corte = (datetime.now(BRT) - timedelta(days=dias)).strftime("%Y-%m-%d")
        links = [e for e in links if _data(e) >= corte]
    links.sort(key=_data, reverse=True)
    return {"campanha": slug, "janela_dias": regra.get("janela_dias"),
            "titulo_modo": regra.get("titulo_modo"), "edicoes": mem.get("edicoes", 0),
            "links": links, "bloqueados": regra.get("bloqueados") or [],
            "liberados": regra.get("liberados") or []}


def rebuild_publicados():
    """Reconstrói os índices do zero a partir dos states. Admin: é operação de manutenção,
    e o índice é 100% derivado — nada se perde, só se recalcula."""
    sm = _sm()
    doc = sm.rebuild_publicados()
    return {"campanhas": {k: len(v.get("links") or []) for k, v in doc.items()}}


def contribuicao_por_fonte(sm=None, campanha=None):
    """Quantas matérias cada fonte publicou, e quantas foram barradas na última pesquisa.
    É o número que falta ao `sources list` para virar decisão: hoje ele diz se o feed
    responde, não se ele entrega.

    Conta o que está NA MEMÓRIA, e a memória só enxerga edição com procedência, que passou a
    ser gravada em 02/09/2026. Fonte de publicação esparsa pode aparecer com zero enquanto a
    memória for curta, então "nunca publicou" aqui quer dizer "não publicou no que a memória
    alcança" — o `curadoria list` mostra quantas edições são."""
    sm = sm or _sm()
    # `estrito`: isto alimenta RELATÓRIO (`sources list`), não a pesquisa. O fail-open que
    # protege a pesquisa de ficar sem newsletter, aqui só produziria uma acusação falsa.
    slug, _regra_, _doc = _regra(sm, campanha, estrito=True)
    doc_pub = sm.get_publicados(slug)
    publicadas, materias = {}, {}
    for e in (doc_pub.get("links") or []):
        fonte = e.get("source") or ""
        if not fonte:
            continue
        publicadas[fonte] = publicadas.get(fonte, 0) + 1
        materias.setdefault(fonte, set()).add(e.get("link"))
    barradas = {}
    # A referência é a edição mais recente POR DATA, não a última linha da queue. A queue
    # ordena por CHAVE (`rows.sort(key=lambda r: r["edition"])`), e o bucket de produção tem
    # 9 chaves que não são data (`webinar-*`, `2026-wNN`, `teste-remetente-*`), nenhuma com
    # campo `campanha`, logo todas lidas como a padrão. Como 'w' > '2' em ASCII,
    # `webinar-ultima-chamada` era o máximo para sempre: a coluna `barradas` ficava 0
    # permanentemente e o `curadoria status` anunciava "sem registro de barrados" no dia em
    # que a trava barrou. Chave que não resolve em data fica FORA em vez de cair no hoje do
    # `_resolve_edition_date`: aquele fallback empataria toda edição de webinar em primeiro
    # lugar, que é o mesmo defeito por outro caminho.
    candidatas = []
    for linha in (sm.get_queue().get("editions") or []):
        if linha.get("campanha", CAMPANHA_PADRAO) != slug or linha.get("stage") == "empty":
            continue
        ed = linha.get("edition") or ""
        # A pergunta é "a CHAVE carrega a data?", e desde a v1.8.0 o id composto também
        # carrega. Com o fullmatch de data solto que estava aqui, `chave_e_data` virava False
        # para toda edição de campanha não-padrão e a escolha passava a depender só do campo
        # `date` — e essa é exatamente a dependência que reintroduz o defeito descrito no
        # comentário acima, agora pelo lado da campanha nova.
        _prefixo, data_do_id = split_edition_id(ed)
        chave_e_data = bool(data_do_id)
        data = data_do_id or (linha.get("date") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data):
            continue
        # Empate de data: ganha a edição cuja CHAVE é a data. Sem isto uma campanha de
        # webinar carimbada no mesmo dia disputaria a vaga com a edição diária.
        candidatas.append((data, chave_e_data, ed))
    ultima = max(candidatas)[2] if candidatas else None
    if ultima:
        health = (sm.get_state(ultima).get("health") or {})
        for item in (health.get("barrados_itens") or []):
            # `fonte`, não `source`: é a chave que o `build_health` do research grava. Ler o
            # nome errado aqui não dá erro nenhum — a coluna só volta 0 para sempre, e uma
            # fonte que só produz repetição fica indistinguível de uma que nunca repete.
            fonte = item.get("fonte") or ""
            if fonte:
                barradas[fonte] = barradas.get(fonte, 0) + 1
    return {"campanha": slug, "edicao_referencia": ultima,
            # Quantas edições a memória alcança. Sem este número o CLI não consegue separar
            # "fonte que não entrega" de "memória curta demais para ter visto essa fonte":
            # procedência só existe desde 02/09, então no dia 1 toda fonte de publicação
            # esparsa aparece com zero, e a tela recomendava desativar fonte saudável.
            "edicoes_na_memoria": doc_pub.get("edicoes"),
            "por_fonte": {f: {"publicadas": publicadas.get(f, 0),
                              "materias": len(materias.get(f, ())),
                              "barradas": barradas.get(f, 0)}
                          for f in set(publicadas) | set(barradas)}}


# --------------------------------------------------------- versao: release e clientes
RELEASE_KEY = "release.json"
CLIENTS_KEY = "clients.json"      # legado: documento único, lido se não houver blobs
CLIENTS_PREFIX = "clients/"       # um blob por pessoa, sem read-modify-write concorrente


def _read_state_json(sm, key, default):
    """Lê uma chave de estado tolerando conteúdo inválido.

    Estado é editável pelo console do GCS, e o schema convida a inspecionar. JSON quebrado
    aqui não pode virar 502 numa rota que nada tem a ver com o arquivo. Valida também a
    FORMA: `[]` e `null` são JSON válido e estouram AttributeError no `.get()` seguinte,
    que é o mesmo estrago que esta guarda existe para impedir."""
    raw = sm.store.read(key)
    if not raw:
        return default
    try:
        d = json.loads(raw)
        if not isinstance(d, dict):
            raise ValueError(f"esperava objeto, veio {type(d).__name__}")
        return d
    except (ValueError, TypeError) as exc:
        print(f"[estado] {key} ilegível ({exc}); seguindo com o default")
        return default


def get_release(sm=None):
    """Nota da ultima versao publicada (o que mudou, escrito por um humano)."""
    return _read_state_json(sm or _sm(), RELEASE_KEY, {})


def set_release(payload):
    """Grava a nota da versao publicada (rota de admin). E o texto que o operador le no
    aviso de update: numero sozinho nao diz se vale a pena atualizar agora."""
    payload = payload or {}
    version = (payload.get("version") or "").strip()
    if not version:
        raise EntradaInvalida("campo 'version' obrigatório")
    doc = {"version": version, "notes": (payload.get("notes") or "").strip(),
           "by": payload.get("_email", ""),
           "at": datetime.now(BRT).isoformat(timespec="seconds")}
    _sm().store.write(RELEASE_KEY, json.dumps(doc, ensure_ascii=False, indent=2))
    return doc


def update_notice(client_version, published_version, sm=None):
    """Aviso que o broker injeta na resposta quando o cliente esta atras. A nota so entra
    se for da versao publicada (nota de release velha confunde mais do que ajuda)."""
    rel = get_release(sm)
    notes = rel.get("notes", "") if rel.get("version") == published_version else ""
    return {"client_version": client_version, "latest_version": published_version,
            "notes": notes,
            "message": (f"woow-news v{client_version} instalada, v{published_version} "
                        f"publicada. Atualize: /plugin marketplace update mk-skills")}


def _client_key(email):
    return f"{CLIENTS_PREFIX}{email.strip().lower().replace('/', '_')}.json"


def get_clients(sm=None):
    """Junta os registros, um blob por pessoa.

    Um arquivo só, lido e reescrito inteiro a cada chamada, perdia a atualização de quem
    escrevesse no meio: com duas instâncias do Cloud Run em paralelo, a última vencia e
    alguém que JÁ tinha atualizado voltava a aparecer como atrasado no texto do release."""
    sm = sm or _sm()
    clientes = {}
    for key in sm.store.list_keys(CLIENTS_PREFIX):
        if not key.endswith(".json"):
            continue
        info = _read_state_json(sm, key, {})
        if info.get("email"):
            clientes[info["email"]] = {k: v for k, v in info.items() if k != "email"}
    if clientes:
        return {"clients": clientes}
    # legado: instalação que ainda tem o clients.json único de antes desta versão
    return _read_state_json(sm, CLIENTS_KEY, {"clients": {}})


def record_client(email, version, path, sm=None):
    """Anota quem chamou o broker e em que versao. Escreve so quando a versao muda ou o
    dia vira: serve para saber quem esta atrasado, nao para auditar cada chamada."""
    if not email:
        return None
    sm = sm or _sm()
    chave = _client_key(email)
    atual = _read_state_json(sm, chave, {})
    agora = datetime.now(BRT)
    mesmo_dia = (atual.get("last_seen") or "")[:10] == agora.strftime("%Y-%m-%d")
    if atual.get("version") == (version or "") and mesmo_dia:
        return {k: v for k, v in atual.items() if k != "email"}
    novo = {"email": email, "version": version or "", "last_path": path or "",
            "last_seen": agora.isoformat(timespec="seconds")}
    sm.store.write(chave, json.dumps(novo, ensure_ascii=False, indent=2))
    return {k: v for k, v in novo.items() if k != "email"}


def _atrasados(registro, published, roster=()):
    """Quem não está na versão publicada.

    Duas famílias: quem foi visto numa versão anterior (inclusive sem versão, que é skill
    velha demais para mandar o header) e quem está no roster e NUNCA chamou o broker. A
    segunda existe porque clients.json nasce vazio: sem ela, no dia do deploy o relatório
    diria "todo mundo em dia" justamente quando ninguém atualizou ainda."""
    def _p(v):
        try:
            return tuple(int(x) for x in (v or "").split("."))
        except (ValueError, AttributeError):
            return None
    pv = _p(published)
    registro = registro or {}
    fora = []
    for email, info in registro.items():
        cv = _p(info.get("version"))
        if pv and (cv is None or cv < pv):
            fora.append({"email": email, "version": info.get("version", ""),
                         "last_seen": info.get("last_seen", ""), "nunca_chamou": False})
    for email in (set(roster or ()) - set(registro)):
        fora.append({"email": email, "version": "", "last_seen": "", "nunca_chamou": True})
    return sorted(fora, key=lambda x: x["email"])


def get_clients_report(published, full=True, email=None, sm=None, roster=()):
    """Quem opera a skill e em que versao. Operador ve a si mesmo e quantos estao
    atrasados; admin ve a tabela inteira. `roster` são os emails autorizados (admin +
    operadores), para contar quem ainda nem apareceu."""
    doc = get_clients(sm)
    registro = doc.get("clients") or {}
    atrasados = _atrasados(registro, published, roster)
    if full:
        return {"published": published, "clients": registro, "atrasados": atrasados,
                "release": get_release(sm)}
    meu = registro.get(email or "") or {}
    return {"published": published, "clients": ({email: meu} if meu else {}),
            "atrasados_total": len(atrasados), "release": get_release(sm)}


# --------------------------------------------------------------- agendamento
def _schedule_key(campanha):
    return f"{SCHEDULE_PREFIX}{campanha}.json"


def get_schedule(sm=None, campanha=None):
    """Agendamento da campanha. Preenche os defaults se ausente.

    Migração sem passo de migração: enquanto `schedules/<padrão>.json` não existir, a
    campanha PADRÃO cai no `schedule.json` legado INTEIRO, `last_run_date` incluso. Ler só
    os campos de configuração e perder o claim faria o tick rodar de novo no dia da
    migração — com `auto_send`, um segundo envio.

    O legado é da padrão e de mais ninguém: herdá-lo numa campanha nova a faria nascer com
    `enabled: True` e mandar e-mail sozinha no primeiro tick."""
    sm = sm or _sm()
    # A leitura valida igual à escrita. Sem isto, `schedule status --campanha woow-beuty`
    # respondia 200 com SCHEDULE_DEFAULTS carimbados com o typo, desenhando uma tela
    # plausível ("Estado: desligado / 10:00 BRT") indistinguível de uma agenda real
    # desligada — enquanto `set_schedule` recusava a mesma string. A assimetria é que faz
    # o operador jurar que ligou a campanha certa.
    campanha = _valida_campanha_existente(sm, campanha)
    raw = sm.store.read(_schedule_key(campanha))
    if raw is None and campanha == CAMPANHA_PADRAO:
        raw = sm.store.read(SCHEDULE_KEY_LEGADO)
    s = json.loads(raw) if raw else {}
    return {**SCHEDULE_DEFAULTS, **s, "campanha": campanha}


def _validate_schedule(s):
    """Valida send_time (HH:MM), weekdays (lista de int 0..6) e until (YYYY-MM-DD|None)."""
    try:
        hh, mm = str(s["send_time"]).split(":")
        h, m = int(hh), int(mm)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError
    except Exception:  # noqa: BLE001
        raise EntradaInvalida(f"send_time inválido (use HH:MM): {s.get('send_time')!r}")
    wd = s.get("weekdays")
    if (not isinstance(wd, list) or not wd
            or any(not isinstance(d, int) or d < 0 or d > 6 for d in wd)):
        raise EntradaInvalida(f"weekdays inválido (lista de int 0=seg..6=dom): {wd!r}")
    until = s.get("until")
    if until not in (None, "") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(until)):
        raise EntradaInvalida(f"until inválido (use YYYY-MM-DD): {until!r}")
    prazo = s.get("prazo_envio")
    if prazo not in (None, ""):
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(prazo))
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise EntradaInvalida(f"prazo_envio inválido (use HH:MM): {prazo!r}")


def set_schedule(payload):
    """Grava o agendamento de UMA campanha. Operador edita sem redeploy. Só os campos do
    agendamento são mexidos; last_run_date é preservado (dedup do tick).

    Sem `campanha`, grava na padrão e DIZ em qual gravou: enquanto só existir a padrão o
    efeito é idêntico ao de antes, e quem tem mais de uma campanha precisa ver o alvo."""
    payload = payload or {}
    sm = _sm()
    campanha = _valida_campanha_existente(sm, payload.get("campanha"))
    s = get_schedule(sm, campanha)
    for k in _SCHEDULE_SET_FIELDS:
        if k in payload:
            s[k] = payload[k]
    if s.get("until") == "":
        s["until"] = None
    if s.get("prazo_envio") == "":
        s["prazo_envio"] = None
    _validate_schedule(s)
    s["set_by"] = payload.get("_email", "")
    s["set_at"] = datetime.now(BRT).isoformat(timespec="seconds")
    _grava_schedule(sm, campanha, s)
    return s


def _neutraliza_schedule(sm, campanha):
    """Zera a agenda de uma campanha removida, em vez de deixar o blob órfão.

    `curadoria remover` tirava o slug de `campanhas.json` e deixava `schedules/<slug>.json`
    no bucket. Recriar o mesmo slug fazia `get_schedule` reencontrar o blob antigo, e a
    campanha "nova" nascia com `enabled: true` e `auto_send: true` herdados: o primeiro tick
    disparava a newsletter sozinho, contra o que o `schema.md` promete.

    Regravar em vez de apagar porque o store (Local e Gcs) não tem `delete` — e aqui as duas
    coisas são equivalentes para todo leitor, porque blob ausente e blob com os defaults
    devolvem o mesmo documento. A única leitura que distingue ausência é o fallback para o
    `schedule.json` legado, e ela é exclusiva da campanha padrão, que este ramo recusa
    remover. Falha de escrita não derruba a remoção: a campanha sai do cadastro de qualquer
    jeito, e o tick nem a enxerga mais."""
    try:
        _grava_schedule(sm, campanha, dict(SCHEDULE_DEFAULTS))
    except Exception as e:  # noqa: BLE001 — o cadastro é a fonte; a agenda é satélite
        print(f"[curadoria] não zerei a agenda de {campanha}: {e}")


def _grava_schedule(sm, campanha, s):
    """Escreve SEMPRE no caminho novo, e sempre o documento resolvido inteiro.

    Gravar só o campo que mudou faria a leitura seguinte encontrar o arquivo novo, parar de
    cair no legado e voltar aos defaults — `enabled: False`, e a newsletter simplesmente
    deixa de sair, sem erro nenhum. O `campanha` sai do documento porque ele é o NOME do
    blob, não conteúdo: guardá-lo dentro cria duas fontes para a mesma coisa."""
    doc = {k: v for k, v in s.items() if k != "campanha"}
    sm.store.write(_schedule_key(campanha), json.dumps(doc, ensure_ascii=False, indent=2))


def _mark_schedule_run(sm, date_str, campanha=None, agora=None):
    """Claim do dia PARA AQUELA CAMPANHA, preservando o resto do documento.

    Por campanha, e não global: com um `last_run_date` só, a primeira campanha elegível do
    dia claima o dia e todas as outras respondem `{"ran": false, "reason": "já rodou hoje"}`
    — 200, nenhuma newsletter, nenhum erro em lugar nenhum, e o operador só descobre pela
    edição que não saiu. É o mesmo motivo que fez `clients/` virar um blob por pessoa.

    Conta também as tentativas do dia (PROD-3167) e carimba o começo desta, a régua do
    `_retomada` para saber se a anterior já terminou. Nomes novos de propósito: produção
    carrega `alert_grace_min`, `last_alert_date` e `window_ended_notified` órfãos de julho, e
    reusar um deles faria o valor antigo voltar a ter efeito no primeiro deploy (issue #26)."""
    campanha = campanha or CAMPANHA_PADRAO
    s = get_schedule(sm, campanha)
    feitas = (s.get("tentativas") or 0) if s.get("tentativas_data") == date_str else 0
    s["last_run_date"] = date_str
    s["tentativas_data"] = date_str
    s["tentativas"] = feitas + 1
    s["tentativa_em"] = (agora or datetime.now(BRT)).astimezone(BRT).isoformat(timespec="seconds")
    _grava_schedule(sm, campanha, s)


def _prazo_envio(sched):
    """Até quando (minutos do dia, BRT) o tick ainda tenta a edição de hoje: o `prazo_envio`
    da agenda ou, sem ele, 3h depois do `send_time`. O Daily Drops das 09:00 fica com 12:00,
    o prazo que o David fixou em 25/10/2026."""
    if sched.get("prazo_envio"):
        hh, mm = str(sched["prazo_envio"]).split(":")
        return int(hh) * 60 + int(mm)
    hh, mm = str(sched.get("send_time", "10:00")).split(":")
    return min(int(hh) * 60 + int(mm) + 180, 23 * 60 + 59)


def _hhmm(minutos):
    return f"{minutos // 60:02d}:{minutos % 60:02d}"


# Teto de uma tentativa, com folga sobre os 900 s de request da function. Começo mais velho que
# isto sem registro nenhum é tentativa que morreu calada: timeout da request, instância
# reciclada. Nada fica no estado, e sem este teto o dia esperaria um registro que nunca vem.
TENTATIVA_MAX_S = 20 * 60


def _morreu_sem_registro(comecou, now_brt):
    try:
        inicio = datetime.fromisoformat(comecou)
    except (TypeError, ValueError):
        return False  # agenda sem `tentativa_em` (anterior à PROD-3167): sem régua, não chuta
    return (now_brt - inicio).total_seconds() >= TENTATIVA_MAX_S


def _retomada(sched, now_brt, estado):
    """Edição de hoje que já rodou e não terminou: tenta de novo? (bool, motivo). Pura.

    O claim nunca é reaberto (PROD-3167): `last_run_date` segue com hoje, e é esta função que
    decide, pelo estado da edição, se o dia ainda tem conserto. Cada caso tem a sua régua.
    Barrada pela revisão do ZMA: tenta até o prazo, porque só passa quando alguém libera no
    painel, e a tentativa é uma chamada só. Falha comum: até 3 por dia e até o prazo, porque
    cada tentativa pode refazer o pipeline inteiro.

    Nos dois, só depois que a tentativa anterior TERMINOU: o tick seguinte pode chegar com ela
    ainda rodando, e tentar de novo ali é corrida contra o próprio broker. Terminou quando o
    registro dela (`ultima_tentativa_em`, `last_error.at`) não é mais velho que o começo
    (`tentativa_em`, gravado no claim), ou quando o começo passou do TENTATIVA_MAX_S sem
    registro nenhum: aí ela morreu calada, e conta como falha."""
    agora = now_brt.hour * 60 + now_brt.minute
    prazo = _prazo_envio(sched)
    comecou = sched.get("tentativa_em") or ""
    envio = estado.get("envio_zma") or {}
    erro_em = ((estado.get("health") or {}).get("last_error") or {}).get("at") or ""
    falhou = bool(erro_em) and erro_em >= comecou
    morreu = not falhou and _morreu_sem_registro(comecou, now_brt)
    if envio.get("status") == "barrado_revisao":
        if agora >= prazo:
            return False, f"barrada pela revisão do Zoho, e passou do prazo ({_hhmm(prazo)} BRT)"
        if (envio.get("ultima_tentativa_em") or "") < comecou and not (falhou or morreu):
            return False, "já rodou hoje (tentativa em andamento)"
        return True, "nova tentativa de envio (barrada pela revisão do Zoho)"
    if not (falhou or morreu):
        return False, "já rodou hoje"
    hoje = now_brt.strftime("%Y-%m-%d")
    feitas = (sched.get("tentativas") or 0) if sched.get("tentativas_data") == hoje else 0
    if feitas >= TENTATIVAS_POR_DIA:
        return False, f"já rodou hoje ({feitas} tentativas)"
    if agora >= prazo:
        return False, f"falhou e passou do prazo ({_hhmm(prazo)} BRT)"
    return True, (f"nova tentativa ({feitas + 1} de {TENTATIVAS_POR_DIA})"
                  + (": a anterior não terminou" if morreu else ""))


def _should_run_now(sched, now_brt, edition_stage, estado=None):
    """Função pura: decide se o tick deve rodar a edição de hoje. Devolve (bool, motivo).
    now_brt é um datetime em BRT; weekday() dá 0=seg..6=dom. `estado` é o state da edição e
    só pesa quando o dia já rodou: é dele que sai a decisão de tentar de novo."""
    if not sched.get("enabled"):
        return False, "agendamento desligado"
    today = now_brt.strftime("%Y-%m-%d")
    if now_brt.weekday() not in (sched.get("weekdays") or []):
        return False, f"hoje ({now_brt.weekday()}) fora dos dias do agendamento"
    until = sched.get("until")
    if until and today > str(until):
        return False, f"fora da janela (until={until})"
    hh, mm = str(sched.get("send_time", "10:00")).split(":")
    if (now_brt.hour * 60 + now_brt.minute) < (int(hh) * 60 + int(mm)):
        return False, f"ainda não deu o horário ({sched.get('send_time')} BRT)"
    done = ("sent",) if sched.get("auto_send") else ("ready", "sent")
    if sched.get("last_run_date") == today:
        if edition_stage in done:
            return False, "já rodou hoje"
        return _retomada(sched, now_brt, estado or {})
    if edition_stage in done:
        return False, f"edição já em '{edition_stage}'"
    return True, "ok"


def run_daily(edition, auto_send=False):
    """Pipeline do dia: research -> generate -> (send se auto_send). Reaproveita run_stage;
    a monotonia de stage no StateManager evita rebaixar/duplicar. Pula se já enviada.

    Estágio cujo posto o estado já alcançou não roda de novo (MAR-194). O `STAGE_RANK` já
    governava a monotonia da escrita; aqui ele passa a governar também o que executar. Sem
    isto, uma segunda tentativa refaria o `generate` inteiro, que são três chamadas ao
    Gemini de texto mais o art-director e o Nano Banana: o retry do tick ficaria caro
    demais para ter teto útil, e a falha no `send` custaria a edição de novo.

    O posto é lido UMA vez, antes de qualquer estágio, porque a decisão do que rodar
    pertence ao estado com que o tick ENTROU. Reler a cada passo daria o mesmo resultado
    hoje, e isso foi medido: nenhum estágio salta o posto do seguinte, então o `researched`
    recém-gravado continua abaixo do `ready` que o `generate` exige. A versão anterior deste
    comentário afirmava que reler barraria o `generate`, e a prova por mutação derrubou a
    afirmação. Ler uma vez segue sendo a escolha, por não amarrar a decisão à ordem em que
    os estágios avançam o estado, mas é escolha de clareza e não de correção.
    """
    sm = _sm()
    stage_atual = sm.get_state(edition).get("stage", "empty")
    if stage_atual == "sent":
        return {"skipped": "já enviada", "edition": edition, "stage": "sent"}
    posto = STAGE_RANK.get(stage_atual, 0)
    if posto < STAGE_RANK["researched"]:
        run_stage(edition, "research", {})
    if posto < STAGE_RANK["ready"]:
        run_stage(edition, "generate", {})
    if auto_send:
        run_stage(edition, "send", {})
    return {"edition": edition, "auto_send": bool(auto_send),
            "stage": sm.get_state(edition).get("stage")}


def _candidatas_do_tick(sm, now, hoje):
    """(aprovadas, ignoradas, erros) para este instante. Cada campanha no seu try.

    `aprovadas` é a fila real: quem rodaria agora. `ignoradas` é o diagnóstico — desligada,
    fora do horário, fora dos dias, já rodou hoje, edição já em 'ready'. As duas ficam
    separadas de propósito: `pendentes`, no retorno do tick, é a fila de espera, e é ela que
    torna o atraso visível. Somar campanha desligada a esse número o esvazia de sentido, e o
    operador perde justamente a resposta de "quantas ainda saem hoje".

    O try por campanha não é zelo: `get_schedule` faz `json.loads` cru e `_should_run_now`
    faz `split(":")` no `send_time`. Um único blob corrompido levantaria antes do try do
    pipeline, e a rota /cron/tick fica FORA do try/except do main.py — vira 500 a cada 15
    minutos, para sempre, e leva junto as campanhas que viriam depois dela no laço. Com N
    arquivos de agenda, essa superfície é N vezes maior do que era com um só."""
    aprovadas, ignoradas, erros = [], [], []
    for slug, regra in sorted(get_curadoria(sm)["campanhas"].items()):
        try:
            edition = edition_id(slug, hoje)
            if not _campanha_ativa(regra):
                # Desativada sai com MOTIVO, e não some: campanha que parou de sair sem
                # nenhuma linha em lugar nenhum é o pior modo de falha desta rota.
                ignoradas.append({"campanha": slug, "edition": edition,
                                  "reason": "campanha desativada"})
                continue
            sched = get_schedule(sm, slug)
            # O stage é lido DENTRO do laço, por campanha. Hoistar este get_state para fora
            # (é de onde ele veio) faria toda campanha herdar o stage da primeira, e o guard
            # de `done` do _should_run_now passaria a bloquear todas ou nenhuma.
            st = sm.get_state(edition)
            stage = st.get("stage", "empty")
            if st.get("type", "news_auto") != "news_auto":
                # `run_daily` não conhece `type`: uma edição manual_html rodada pelo cron cai
                # em `_generate_manual_html` sem payload e morre em 'manual_html exige html e
                # subject'. Fica de fora com motivo, em vez de estourar todo dia às 10h.
                ignoradas.append({"campanha": slug, "edition": edition,
                                  "reason": f"edição é '{st.get('type')}', não news_auto"})
                continue
            ok, motivo = _should_run_now(sched, now, stage, st)
            if ok:
                aprovadas.append((sched.get("last_run_date") or "", slug, edition, sched))
            else:
                ignoradas.append({"campanha": slug, "edition": edition, "reason": motivo})
        except Exception as e:  # noqa: BLE001 — 1 campanha não pode quebrar as outras
            print(f"[tick] {slug} falhou antes de rodar: {e}")
            erros.append({"campanha": slug, "error": str(e)[:500]})
    # Vencida há mais tempo primeiro: `last_run_date` vazio (nunca rodou) ordena antes de
    # qualquer data, que é exatamente a prioridade certa. No mesmo dia, a de tentativa mais
    # antiga: duas edições barradas pela revisão voltam em todo tick, e pelo slug a primeira
    # rodaria sempre e a outra nunca seria reenviada.
    aprovadas.sort(key=lambda t: (t[0], t[3].get("tentativa_em") or "", t[1]))
    return aprovadas, ignoradas, erros


def cron_tick():
    """Bate pelo Cloud Scheduler (cron-token). Roda UMA campanha por tick.

    Uma, e não N em série: cada pipeline tem o timeout de 600s do `_run_script`, e N deles
    numa request de Cloud Run soma N vezes esse teto e estoura o attempt-deadline de 900s do
    Scheduler. Com o tick a cada 15 min, N campanhas no mesmo horário saem em N ticks, e o
    `pendentes` do retorno torna o atraso visível em vez de misterioso.

    A escolhida é a vencida há mais tempo. Claima ANTES de rodar (evita tick duplo/re-send) e
    o claim é por campanha — ver `_mark_schedule_run`. Ao fim espelha o estado pro Firebase.

    Antes de escolher, fecha o dia das edições barradas pela revisão do ZMA que passaram do
    prazo. As que ainda estão no prazo voltam pelo `_retomada`, como candidatas comuns.
    """
    sm = _sm()
    now = datetime.now(BRT)
    hoje = now.strftime("%Y-%m-%d")
    prazos = _fecha_prazos(sm, now, hoje)
    aprovadas, ignoradas, erros = _candidatas_do_tick(sm, now, hoje)
    extra = {"prazos": prazos} if prazos else {}

    if not aprovadas:
        if prazos:
            sm.sync_to_firebase()  # o prazo mudou o estado, e o painel lê o espelho
        return {"ran": False, "reason": "nenhuma campanha vencida agora",
                "pendentes": [], "ignoradas": ignoradas, "erros": erros, **extra}

    _lrd, slug, edition, sched = aprovadas[0]
    # `pendentes` são só as APROVADAS que ficaram para o próximo tick: é a fila de espera, o
    # número que responde "quantas ainda saem hoje". O diagnóstico do resto vai em
    # `ignoradas`.
    pendentes = [{"campanha": s, "edition": e} for _l, s, e, _sc in aprovadas[1:]]
    _mark_schedule_run(sm, hoje, slug, now)  # claim: nova tentativa só pelo `_retomada`
    # `run_daily` nunca gravou o campo `campanha`, e `create_campaign` é o único escritor
    # dele. Sem esta escrita, TODA edição nascida do cron — de qualquer campanha — cairia em
    # `publicados/daily-drops.json` no rebuild, barrando a pauta da campanha errada.
    #
    # No seu PRÓPRIO try, e não solta entre o claim e o pipeline: o dia já está claimado neste
    # ponto, e uma falha transitória de escrita aqui levantava para fora do `cron_tick` — que
    # fica fora do try/except do main.py, virando 500 — com `run_daily` nunca chamado. Todos
    # os ticks seguintes responderiam "já rodou hoje", e a newsletter não sairia mais naquele
    # dia. O índice de publicados é DERIVADO e se refaz; um dia perdido, não. Por isso o
    # pipeline segue, e a falha sobe no retorno em vez de sumir.
    if slug != CAMPANHA_PADRAO and campanha_da_edicao(sm.get_state(edition)) != slug:
        try:
            sm.upsert_edition(edition, {"campanha": slug})
        except Exception as e:  # noqa: BLE001 — dia já claimado; perder o dia é pior
            print(f"[tick] {slug}: não gravei o campo campanha em {edition}: {e}")
            erros.append({"campanha": slug, "edition": edition,
                          "error": f"campo campanha não gravado: {str(e)[:400]}"})
    try:
        result = run_daily(edition, sched.get("auto_send"))
    except EnvioBarradoPelaRevisao as e:
        # Não é falha do pipeline: a edição está pronta e o ZMA segura o envio até alguém
        # liberar no painel. O `_retomada` a traz de volta a cada tick, até o prazo.
        result = {"edition": edition, "barrado_revisao": True, "error": str(e)[:500]}
    except Exception as e:  # noqa: BLE001: dia já claimado; erro fica no health, sem 500
        result = {"edition": edition, "error": str(e)[:500]}
    # Aviso ANTES do envio (MAR-484): edição em 'ready' esperando revisão, ou estágio que
    # falhou. 'sent' não avisa, o e-mail já chegou a quem seria avisado, salvo a edição que
    # sai depois de barrada pela revisão do ZMA. Nunca levanta.
    aviso = _avisa_do_tick(sm, slug, edition, now, result)
    print(f"[aviso {edition}] {aviso}")
    sm.sync_to_firebase()
    return {"ran": True, "campanha": slug, "pendentes": pendentes, "ignoradas": ignoradas,
            "erros": erros, "aviso": aviso, **extra, **result}


def _avisa_do_tick(sm, slug, edition, now, result):
    """Escolhe e manda o aviso do que o tick fez. Nunca levanta.

    Barrada pela revisão avisa UMA vez por edição, marcando quem libera: a cada 15 min a nova
    tentativa barrada repetiria a menção até o prazo. A edição que sai depois de barrada fecha
    o assunto com "saiu". A que já constava como enviada vira `sent` sem sair por esta
    tentativa, e avisa: duas campanhas com o mesmo nome no mesmo dia contam como uma. Falha
    comum diz se ainda há tentativa, e até quando."""
    try:
        st = sm.get_state(edition)
        sched = get_schedule(sm, slug)
    except Exception as e:  # noqa: BLE001: aviso é observabilidade, não parte da entrega
        return f"falhou: {type(e).__name__}: {e}"[:200]
    envio = st.get("envio_zma") or {}
    avisos = envio.get("avisos") or []
    contexto = {"prazo": _hhmm(_prazo_envio(sched)), "tentativa": sched.get("tentativas"),
                "tentativas_max": TENTATIVAS_POR_DIA}
    erro, evento = result.get("error"), None
    if result.get("barrado_revisao"):
        if "revisao" in avisos:
            return "ja_avisado"
        erro, evento = None, "revisao"
    elif st.get("stage") == "sent" and "revisao" in avisos and "saiu" not in avisos:
        evento = "saiu"
    elif st.get("stage") == "sent" and envio.get("ja_tinha_saido") and "ja_saiu" not in avisos:
        evento = "ja_saiu"
    elif erro:
        contexto["nova_tentativa"] = _retomada(sched, now, st)[0]
    aviso = notify.avisa(st, edition, erro, evento=evento, contexto=contexto)
    if evento and aviso == "enviado":
        _anota_aviso(sm, edition, evento)
    return aviso


def _anota_aviso(sm, edition, evento):
    """Registra no `envio_zma` que o aviso saiu, para o tick seguinte não repetir."""
    try:
        envio = dict(sm.get_state(edition).get("envio_zma") or {})
        envio["avisos"] = list(envio.get("avisos") or []) + [evento]
        sm.upsert_edition(edition, {"envio_zma": envio})
    except Exception as e:  # noqa: BLE001: aviso repetido é melhor que tick derrubado
        print(f"[aviso] não anotei '{evento}' em {edition}: {e}")


def _confere_no_zma(envio):
    """Resultado do `send_zma.py --check` (ja_enviada | pendente | nao_conferido), ou {}."""
    wd = _envmk_workdir()
    try:
        args = ["--check", "--campaign-key", envio.get("campaign_key") or ""]
        if envio.get("campaign_name"):
            args += ["--campaign-name", envio["campaign_name"]]
        return _resultado_envio(_run_script_proc(wd, "send_zma.py", args).stdout)
    finally:
        shutil.rmtree(wd, ignore_errors=True)


def _fecha_prazos(sm, now, hoje):
    """Fecha o dia das edições barradas pela revisão que passaram do prazo. Nunca levanta.

    Confere no ZMA antes de declarar que não saiu: a edição pode ter sido liberada e enviada
    pelo painel entre o último tick antes do prazo e ele. O dia fechado cujo aviso não chegou
    (Slack fora do ar) volta no tick seguinte até o aviso sair. Cada campanha no seu try, pelo
    mesmo motivo do `_candidatas_do_tick`."""
    fechadas = []
    agora = now.hour * 60 + now.minute
    try:
        campanhas = sorted(get_curadoria(sm)["campanhas"])
    except Exception as e:  # noqa: BLE001
        print(f"[prazo] não li as campanhas: {e}")
        return fechadas
    for slug in campanhas:
        try:
            edition = edition_id(slug, hoje)
            envio = dict(sm.get_state(edition).get("envio_zma") or {})
            if envio.get("status") not in ("barrado_revisao", "prazo_vencido"):
                continue
            if envio["status"] == "prazo_vencido" and "prazo" in (envio.get("avisos") or []):
                continue
            sched = get_schedule(sm, slug)
            if not sched.get("auto_send"):
                # Sem envio automático o broker nunca tentou de novo: "parou de tentar" seria
                # falso, e quem disparou à mão já recebeu a recusa.
                continue
            prazo = _prazo_envio(sched)
            if agora < prazo:
                continue
            res = _confere_no_zma(envio)
            contexto = {"prazo": _hhmm(prazo)}
            if res.get("tipo") == "ja_enviada":
                envio = _proximo_envio(envio, res, 0, now.isoformat(timespec="seconds"))
                sm.upsert_edition(edition, {"stage": "sent", "envio_zma": envio,
                                            "campaign_key": envio.get("campaign_key", "")})
                _clear_stage_error(sm, edition)
                evento = "saiu"
            else:
                envio["status"] = "prazo_vencido"
                sm.upsert_edition(edition, {"envio_zma": envio})
                contexto["conferido"] = res.get("tipo") == "pendente"
                evento = "prazo"
            st = sm.get_state(edition)
            avisos = (st.get("envio_zma") or {}).get("avisos") or []
            aviso = "ja_avisado"
            if evento not in avisos and (evento != "saiu" or "revisao" in avisos):
                aviso = notify.avisa(st, edition, None, evento=evento, contexto=contexto)
                if aviso == "enviado":
                    _anota_aviso(sm, edition, evento)
            fechadas.append({"campanha": slug, "edition": edition, "evento": evento,
                             "aviso": aviso})
        except Exception as e:  # noqa: BLE001: uma campanha não derruba o tick
            print(f"[prazo] {slug}: {e}")
    return fechadas
