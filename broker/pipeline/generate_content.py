#!/usr/bin/env python3
"""Geração de conteúdo da WooW! Daily Drops: curadoria + redação via Gemini.

Uso:
    python3 generate_content.py --edition 2026-w25 [--date "quarta-feira, 18 de junho de 2026"]

Lê os candidatos revisados (content/<edition>.research.json) e roda 3 etapas Gemini,
cada uma com seu prompt versionado em config/prompts/ (editável pelo João sem tocar
no código, liga com MAR-134):

    1. classify.md  -> filtra os candidatos pelo território editorial
    2. score.md     -> pontua 0-100 e ordena (rubrica do Revisor)
    3. write.md     -> redige a edição no formato WooW (Escritor), schema fixo de 8 campos

Saídas:
    content/<edition>.json  -> conteúdo estruturado (contrato dos "drops", consumido
                               pelo template WooW na frente A do HTML)
    content/<edition>.md    -> front-matter que o send_zma.py lê + corpo legível

NÃO envia nada. A perna de envio é o send_zma.py, rodada depois, à parte.
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("Faltam dependências. Rode: pip3 install pyyaml")

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config"
PROMPTS = CONFIG / "prompts"
CONTENT = BASE / "content"

# Redefinido aqui, sem importar de state_manager/research, porque este script roda isolado
# (uso no topo do arquivo). O container (Dockerfile/provision.sh) não fixa TZ e roda em UTC;
# datetime.now() sem fuso, chamado à noite em BRT, já cai no dia seguinte. É essa data que
# vira edition_date e a trava de repetição usa para recortar a janela de memória, então o
# erro de fuso aqui derruba a trava, não só o texto exibido.
BRT = timezone(timedelta(hours=-3))

# Acumulador de uso de tokens por etapa (lido pelo orchestrator/cost_tracker).
# Aditivo: não altera a lógica de curadoria/redação.
USAGE = {}

WEEKDAYS = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira",
            "sexta-feira", "sábado", "domingo"]
MONTHS = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
          "agosto", "setembro", "outubro", "novembro", "dezembro"]

# Os campos que o JSON gerado PRECISA ter. Continua sendo o default de fábrica: desde a
# v1.8.0 o formato da campanha pode declarar outra lista (config/formatos.yaml), e este valor
# é o que vale quando não há formato escolhido, quando o catálogo some ou quando ele está
# ilegível. O default É o comportamento de antes, e é ele que a suíte antiga prende.
REQUIRED_FIELDS = ["cabecalho", "titulo_edicao", "sumario", "manchete"]
FORMATO_DEFAULT = {"prompt_write": "write.md", "template": "woow-daily-drops.html.j2",
                   "campos_obrigatorios": list(REQUIRED_FIELDS)}

# Os 5 blocos de notícia, na ordem em que a edição os apresenta. Só a manchete é
# obrigatória: com o pool curto a edição encolhe (piso em MIN_BLOCOS) em vez de ser
# completada com item inventado, que foi o defeito de 24/08, 31/08 e 02/09 (MAR-483).
BLOCK_FIELDS = ["manchete", "secundaria_1", "secundaria_2", "sinal_1", "sinal_2"]
MIN_BLOCOS = 3

# A frase clicável chega marcada, sem href: quem escreve o link é este arquivo, copiando
# o campo `link` do item de pauta. O Escritor não recebe URL nenhuma (ver write_edition).
LINK_MARK_RE = re.compile(r"<strong\b[^>]*\bdata-link\b[^>]*>(.*?)</strong>",
                          re.DOTALL | re.IGNORECASE)
# href com aspas duplas, simples OU sem aspas: <a href=https://x> é HTML válido o bastante
# para o cliente de e-mail abrir, então tem que ser visível para a guarda de procedência.
ANCHOR_RE = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)

# UA de browser na checagem de link: publisher que barra agente desconhecido devolveria
# 403 e sujaria o relatório. A checagem registra, não bloqueia.
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def load_env(start: Path) -> dict:
    """Lê o .envmk subindo os diretórios pais (mesma estratégia do send_zma.py)."""
    for parent in [start] + list(start.parents):
        env_path = parent / ".envmk"
        if env_path.exists():
            env = {}
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
            return env
    sys.exit("Não encontrei .envmk subindo a partir de " + str(start))


def load_yaml(name):
    return yaml.safe_load((CONFIG / name).read_text(encoding="utf-8"))


def load_prompt(name):
    return (PROMPTS / name).read_text(encoding="utf-8")


# O resolvedor abaixo está DUPLICADO em generate_content.py e render_newsletter.py, de
# propósito. `_run_script` copia UM arquivo para o workdir e roda com BASE = workdir: um
# módulo compartilhado em pipeline/ simplesmente não chegaria lá. Os dois já duplicam BRT,
# load_env e o carregamento de YAML pela mesma razão.
def formato_cfg():
    """Formato editorial desta edição: prompt do Escritor, template e campos obrigatórios.

    Sai de dois arquivos que o orchestrator já injeta no workdir: a chave `formato` do
    newsletter.yaml (escrita pelo perfil da campanha) e o catálogo em formatos.yaml. O script
    continua sem saber o que é campanha — ele lê arquivo, como já lê feeds.yaml e
    publicados.json.

    NUNCA levanta. Qualquer buraco (chave ausente, catálogo sumido, entrada malformada) cai
    no formato de hoje: um deploy parcial não pode virar edição não publicada."""
    try:
        nome = ((load_yaml("newsletter.yaml") or {}).get("formato") or "").strip()
    except Exception as exc:  # noqa: BLE001
        print(f"[formato] não li o newsletter.yaml ({exc}); usando o formato de hoje")
        return dict(FORMATO_DEFAULT)
    if not nome:
        return dict(FORMATO_DEFAULT)
    try:
        catalogo = (load_yaml("formatos.yaml") or {}).get("formatos") or {}
    except Exception as exc:  # noqa: BLE001
        print(f"[formato] formatos.yaml ilegível ({exc}); usando o formato de hoje")
        return dict(FORMATO_DEFAULT)
    cfg = catalogo.get(nome)
    if not isinstance(cfg, dict):
        print(f"[formato] {nome!r} não está no formatos.yaml; usando o formato de hoje")
        return dict(FORMATO_DEFAULT)
    campos = cfg.get("campos_obrigatorios")
    campos = [c for c in campos if isinstance(c, str) and c.strip()] \
        if isinstance(campos, list) else []
    return {"prompt_write": cfg.get("prompt_write") or FORMATO_DEFAULT["prompt_write"],
            "template": cfg.get("template") or FORMATO_DEFAULT["template"],
            "campos_obrigatorios": campos or list(FORMATO_DEFAULT["campos_obrigatorios"])}


def _agora_brt() -> datetime:
    """Ponto único de leitura do relógio neste arquivo. Os quatro usos (edition_date do
    prompt, edition_date gravado, checked_at e generated_at) chamam esta função em vez de
    `datetime.now(BRT)` solto, para que um teste (test_edition_date_brt.py) baste congelar
    aqui e cubra os quatro de uma vez, sem depender de ninguém repetir o argumento BRT."""
    return datetime.now(BRT)


def ptbr_date(dt: datetime) -> str:
    return f"{WEEKDAYS[dt.weekday()]}, {dt.day:02d} de {MONTHS[dt.month - 1]} de {dt.year}"


def strip_html(raw: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw or "")).strip()


# --------------------------------------------------------------------- retry (MAR-194)
# O incidente de 2026-07-07 foi output malformado INTERMITENTE do Gemini: a chamada
# seguinte teria funcionado, e não houve chamada seguinte. Por isso o que se repete não é
# só falha de rede: um 200 cujo corpo não vira o que foi pedido é da mesma família.
#
# Este bloco é DUPLICADO em generate_image.py, como load_env e BRT já são. `_run_script`
# copia UM script por vez para o workdir, então módulo compartilhado em pipeline/ não
# chega lá. A alternativa era deixar a imagem sem proteção, e uma instabilidade do Nano
# Banana derruba a edição igual à do Gemini de texto.
MAX_TENTATIVAS = 3
BACKOFF_BASE = 2
# 408, 429 e a família 5xx passam sozinhos. 400/401/403/404 são defeito de quem chama
# (prompt inválido, chave errada, modelo que não existe): repetir atrasa o erro e gasta cota.
STATUS_TRANSITORIO = {408, 429, 500, 502, 503, 504}


class _Transitorio(Exception):
    """Falha que a chamada seguinte provavelmente não teria."""


def _com_retry(descricao, tentativa_unica):
    """Repete `tentativa_unica` enquanto ela levantar _Transitorio, com backoff crescente.

    Esgotado o teto, sai com sys.exit e não com raise, porque é o contrato que o resto do
    pipeline já tem: o orchestrator lê o returncode do subprocesso, não a exceção.
    """
    ultimo = ""
    for tentativa in range(1, MAX_TENTATIVAS + 1):
        try:
            return tentativa_unica()
        except _Transitorio as e:
            ultimo = str(e)
            if tentativa == MAX_TENTATIVAS:
                break
            espera = BACKOFF_BASE ** tentativa
            print(f"[retry {tentativa}/{MAX_TENTATIVAS}] {descricao}: {ultimo[:200]}. "
                  f"Nova tentativa em {espera}s.", file=sys.stderr)
            time.sleep(espera)
    sys.exit(f"{descricao} falhou em {MAX_TENTATIVAS} tentativas: {ultimo[:500]}")


def _payload_gemini(req, timeout, descricao):
    """Faz a chamada e devolve o payload parseado. Levanta _Transitorio no que se repete,
    sai na hora no que não se repete."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            bruto = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        msg = f"{descricao} HTTP {e.code}: {e.read().decode('utf-8')[:500]}"
        if e.code in STATUS_TRANSITORIO:
            raise _Transitorio(msg)
        sys.exit(msg)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        raise _Transitorio(f"{descricao} sem resposta: {type(e).__name__}: {e}")
    try:
        return json.loads(bruto)
    except json.JSONDecodeError:
        # 200 com corpo que não é JSON: proxy ou CDN respondendo por cima da API. Este
        # json.loads era o único sem guarda, e subia como traceback cru.
        raise _Transitorio(f"{descricao} devolveu corpo não-JSON: {bruto[:300]}")


def gemini_json(cfg, api_key, model, system_prompt, user_data, expect,
                thinking_budget=0, max_tokens=8192):
    """Chama Gemini via REST e devolve JSON (list ou dict). Sem SDK, só stdlib.

    Em modelos 2.5 (thinking), os tokens de raciocínio consomem maxOutputTokens. Por
    isso thinking_budget=0 nas etapas mecânicas (classify/score) evita truncar o JSON;
    a etapa criativa (write) usa budget > 0 e maxOutputTokens folgado.

    Repete o que é transitório (MAR-194). O gasto ACUMULA entre as tentativas: tentativa
    que falhou no parse consumiu tokens de verdade, e contar só a última subestimaria a
    conta. Entre chamadas o comportamento segue o de antes, a última sobrescreve.
    """
    url = f"{cfg['endpoint']}/{model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_data}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": cfg.get("temperature", 0.4),
            "maxOutputTokens": max_tokens,
            "thinkingConfig": {"thinkingBudget": thinking_budget},
        },
    }
    descricao = f"Gemini ({model})"
    gasto = {"input": 0, "output": 0, "thinking": 0}

    def _uma_tentativa():
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        payload = _payload_gemini(req, 120, descricao)
        um = payload.get("usageMetadata", {})
        gasto["input"] += um.get("promptTokenCount", 0)
        gasto["output"] += um.get("candidatesTokenCount", 0)
        gasto["thinking"] += um.get("thoughtsTokenCount", 0)
        USAGE[model] = dict(gasto)
        try:
            text = payload["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError):
            # 200 sem texto é o que o bloqueio de safety devolve, e ele é intermitente.
            raise _Transitorio(f"{descricao} sem texto: {json.dumps(payload)[:500]}")
        text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # tenta achar o primeiro array/objeto balanceado
            m = re.search(r"(\[.*\]|\{.*\})", text, re.DOTALL)
            if not m:
                raise _Transitorio(f"{descricao} não devolveu JSON: {text[:300]}")
            try:
                data = json.loads(m.group(1))
            except json.JSONDecodeError:
                # Truncado no meio: o regex casa até o fim do texto sem fechar. Era o
                # segundo json.loads sem guarda, e também subia como traceback cru.
                raise _Transitorio(f"{descricao} devolveu JSON truncado: {text[:300]}")
        if expect is list and not isinstance(data, list):
            data = data.get("items") or data.get("noticias") or list(data.values())
        return data

    return _com_retry(descricao, _uma_tentativa)


def _slim(items, content_len):
    """Versão enxuta para mandar ao LLM: só o necessário para classificar/pontuar."""
    return [{
        "id": c["id"], "title": c.get("title", ""),
        "content": (c.get("content") or "")[:content_len],
        "source": c.get("source", ""), "categories": c.get("categories", ""),
        "date": (c.get("date") or "")[:10],
    } for c in items]


def _ids_from(result):
    """Aceita [3,7] ou [{"id":3},...] e devolve o conjunto de ids."""
    ids = set()
    for r in result:
        ids.add(r if isinstance(r, int) else r.get("id"))
    return {i for i in ids if i is not None}


def classify(cfg, key, prompt, candidates):
    """Filtra pelo território. O LLM devolve só os ids aceitos; reanexamos por id."""
    data = "Notícias para classificar (JSON):\n" + json.dumps(_slim(candidates, 500), ensure_ascii=False)
    result = gemini_json(cfg, key, cfg["model_classify"], prompt, data, expect=list,
                         thinking_budget=0, max_tokens=2048)
    accepted = _ids_from(result)
    return [c for c in candidates if c["id"] in accepted]


def score(cfg, key, prompt, items, temas=None):
    """Pontua 0-100. O LLM devolve {id, score, ...}; mergeamos no item completo por id.

    Com `temas` (slugs da campanha), cada item sai também com `tema`: o slug que o modelo
    escolheu, se for um da lista, ou "" (sem tema). O tema entra NESTA chamada e não numa
    nova: o modelo já lê a matéria inteira para pontuar, e uma etapa só para etiquetar
    custaria outra ida ao Gemini por edição. Sem `temas`, o item sai com as chaves de antes."""
    data = "Notícias para avaliar (JSON):\n" + json.dumps(_slim(items, 800), ensure_ascii=False)
    result = gemini_json(cfg, key, cfg["model_score"], prompt, data, expect=list,
                         thinking_budget=0, max_tokens=8192)
    by_id = {c["id"]: c for c in items}
    validos = set(temas or ())
    scored = []
    for r in result:
        item = by_id.get(r.get("id"))
        if item:
            novo = {**item, "score": r.get("score", 0),
                    "score_justification": r.get("score_justification", ""),
                    "low_relevance": r.get("low_relevance", False)}
            if validos:
                bruto = r.get("tema")
                tema = bruto.strip().lower() if isinstance(bruto, str) else ""
                novo["tema"] = tema if tema in validos else ""
            scored.append(novo)
    return sorted(scored, key=lambda x: x.get("score", 0), reverse=True)


# --------------------------------------------------------- temas e variedade (PROD-4409)
# Os dados editoriais da campanha (temas, variedade, histórico) chegam num arquivo que o
# orchestrator escreve no workdir, como feeds.yaml e publicados.json. O prompt e o HTML
# continuam no Git; o que muda por campanha é dado.
def editorial_cfg():
    """Lê config/editorial.json. NUNCA levanta: ausente, podre ou de forma errada devolve
    {}, que é o comportamento de antes (sem tema, sem variedade)."""
    try:
        doc = json.loads((CONFIG / "editorial.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    return doc if isinstance(doc, dict) else {}


def _slugs(temas):
    return [t["slug"] for t in (temas or []) if isinstance(t, dict)
            and isinstance(t.get("slug"), str) and t["slug"].strip()]


def secao_temas(temas):
    """Instrução acrescentada ao score.md quando a campanha tem temas. O modelo escolhe UM
    slug por notícia, e só isso: penalidade e teto são aplicados depois, pelo código."""
    linhas = [f'- `{t["slug"]}`: {t.get("descricao") or ""}'.rstrip()
              for t in (temas or []) if isinstance(t, dict) and t.get("slug")]
    if not linhas:
        return ""
    return ("\n\n## Tema de cada notícia\n\n"
            "Para cada notícia, acrescente ao objeto de saída o campo \"tema\" com UM dos "
            "slugs abaixo, o que melhor descreve o assunto principal. Se nenhum couber, use "
            "\"\". Não invente slug, não traduza e não combine dois. O tema não muda a nota.\n\n"
            + "\n".join(linhas) + "\n")


# Mesmos tetos do broker (orchestrator.REGRA_PONTOS_MAX). Duplicado porque este script roda
# isolado no workdir; o broker já recusa na gravação, e aqui é só para não confiar no arquivo.
REGRA_PONTOS_MAX = 30


def _regras_validas(regras):
    out = []
    for r in (regras or []):
        if not isinstance(r, dict):
            continue
        texto, pontos = r.get("texto"), r.get("pontos")
        if not isinstance(texto, str) or not texto.strip() or isinstance(pontos, bool) \
                or not isinstance(pontos, int) or not 0 < abs(pontos) <= REGRA_PONTOS_MAX:
            continue
        out.append({"id": str(r.get("id") or ""), "texto": " ".join(texto.split()),
                    "pontos": pontos})
    return out


def secao_regras(regras):
    """As regras do operador, acrescentadas ao score.md depois das de fábrica. Quem aplica é
    o modelo, como as bonificações e penalizações que já estão no prompt."""
    linhas = [f"- [{r['id']}] {r['pontos']:+d}: {r['texto']}" for r in (regras or [])]
    if not linhas:
        return ""
    return ("\n\n## Regras desta campanha\n\n"
            "Além das bonificações e penalizações acima, aplique estas, definidas por quem "
            "opera a campanha. Cada uma soma ou subtrai do score final os pontos indicados, só "
            "quando a notícia se encaixa na descrição. O score final continua entre 0 e 100.\n\n"
            + "\n".join(linhas) + "\n")


def _int(valor, padrao):
    return valor if isinstance(valor, int) and not isinstance(valor, bool) else padrao


def aplica_variedade(scored, temas, variedade, historico, pool_size):
    """Penalidade por tema repetido e teto de notas do mesmo tema, depois da nota do modelo.

    Devolve (pool, relatório). Sem `temas`, devolve os `pool_size` primeiros como antes e
    relatório None: campanha sem temas roda igual.

    1. Conta em quantas das últimas `janela_edicoes` edições cada tema apareceu (edição, não
       nota: duas notas do mesmo tema numa edição são uma aparição).
    2. Tema com `limite_aparicoes` ou mais perde `penalidade` pontos, sem ir abaixo de 0. A
       nota original fica em `score_modelo`, para o relatório e para quem confere.
    3. Reordena pela nota ajustada e monta o pool do Escritor com no máximo
       `max_por_edicao` notas por tema. Como o Escritor só escreve o que está no pool, a
       edição também sai com no máximo isso. Nota sem tema não entra no teto.
    4. Se o teto deixar o pool abaixo do piso de blocos (pauta de um tema só), completa com
       as melhores cortadas e marca `relaxada`: edição com 3 notas do mesmo tema é melhor
       que edição nenhuma."""
    if not temas:
        return scored[:pool_size], None
    variedade = variedade or {}
    max_ed = _int(variedade.get("max_por_edicao"), 2)
    janela = _int(variedade.get("janela_edicoes"), 7)
    limite = _int(variedade.get("limite_aparicoes"), 2)
    penalidade = _int(variedade.get("penalidade"), 15)

    recorte = (historico or [])[-janela:] if janela > 0 else []
    aparicoes = {}
    for ed in recorte:
        for t in {t for t in (ed.get("temas") or []) if t}:
            aparicoes[t] = aparicoes.get(t, 0) + 1

    ajustados, penalizados = [], []
    for item in scored:
        tema = item.get("tema") or ""
        if tema and penalidade > 0 and aparicoes.get(tema, 0) >= limite:
            de = item.get("score", 0) or 0
            para = max(0, de - penalidade)
            item = {**item, "score": para, "score_modelo": de, "penalidade_tema": penalidade}
            penalizados.append({"id": item.get("id"), "tema": tema, "de": de, "para": para})
        ajustados.append(item)
    # sorted é estável: empate de nota mantém a ordem do modelo.
    ajustados = sorted(ajustados, key=lambda x: x.get("score", 0) or 0, reverse=True)

    pool, cortados, por_tema = [], [], {}
    for item in ajustados:
        if len(pool) >= pool_size:
            break
        tema = item.get("tema") or ""
        if tema and por_tema.get(tema, 0) >= max_ed:
            cortados.append(item)
            continue
        pool.append(item)
        if tema:
            por_tema[tema] = por_tema.get(tema, 0) + 1
    relaxada = False
    while len(pool) < min(MIN_BLOCOS, pool_size) and cortados:
        pool.append(cortados.pop(0))
        relaxada = True
    if relaxada:
        pool.sort(key=lambda x: x.get("score", 0) or 0, reverse=True)

    rel = {"aparicoes": aparicoes, "penalizados": penalizados,
           "cortados_pelo_teto": [{"id": c.get("id"), "tema": c.get("tema")} for c in cortados],
           "relaxada": relaxada,
           "variedade": {"max_por_edicao": max_ed, "janela_edicoes": janela,
                         "limite_aparicoes": limite, "penalidade": penalidade}}
    return pool, rel


# O único campo que o Escritor não pode ver. Tirar SÓ o link, em vez de reduzir o pool ao
# _slim de classify/score, preserva o texto integral da matéria e o `score`: o prompt manda
# escolher a manchete pelo maior score em cinco pontos diferentes, e enxugar demais aqui
# trocaria uma alucinação de link por uma seleção pior.
CAMPOS_FORA_DO_ESCRITOR = ("link",)


def _para_escritor(pool):
    return [{k: v for k, v in c.items() if k not in CAMPOS_FORA_DO_ESCRITOR} for c in pool]


def write_edition(cfg, key, prompt, pool, edition_date):
    """Redige a edição. O pool vai ENXUTO, sem o campo `link`: o Escritor aponta a fonte
    pelo `id` e não tem URL para copiar nem para inventar. A alucinação de 31/08 aconteceu
    com os links reais dentro do prompt, então tirá-los é parte da correção, não detalhe."""
    data = (f"DATA DA EDIÇÃO: {edition_date}\n\n"
            "Notícias pontuadas para esta edição (JSON):\n"
            + json.dumps(_para_escritor(pool), ensure_ascii=False))
    # etapa criativa: deixa o Escritor raciocinar (checklist de 16 itens), com folga de output
    return gemini_json(cfg, key, cfg["model_write"], prompt, data, expect=dict,
                       thinking_budget=cfg.get("write_thinking_budget", 4096),
                       max_tokens=16384)


# ------------------------------------------------------------------ procedência do link
def _norm_link(u):
    """Normaliza para comparar href com link de pauta: entidade HTML, barra final e caixa.

    O unescape não é detalhe: o href sai do corpo já escapado (`&amp;`, `&quot;`) e o link
    da pauta é cru, então sem ele um link legítimo com querystring seria lido como forasteiro."""
    return html.unescape((u or "").strip()).rstrip("/").lower()


def _hrefs(corpo):
    """Todos os destinos de <a> do corpo, com ou sem aspas."""
    return [next(g for g in m.groups() if g is not None) for m in ANCHOR_RE.finditer(corpo or "")]


def _texto(valor):
    """Campo de texto puro que o template interpola SEM escape (autoescape está off em
    render_newsletter.jinja_env). Tag aqui vira HTML vivo: um <a href> no sumário, na
    headline ou no título sai clicável no e-mail com procedência zero, que é o mesmo dano
    que bind_links existe para impedir."""
    return strip_html(valor) if isinstance(valor, str) else ""


def _formas(link):
    """As duas formas em que um link da pauta pode aparecer no HTML: crua e escapada.

    Precisa das duas porque `html.unescape` não é simétrico numa querystring: um link com
    `&sect=`, `&copy=`, `&times=` ou `&not=` vira `§=`, `©=`, `×=` quando desescapado cru,
    mas o href injetado passou antes por `html.escape` (`&` -> `&amp;`) e desescapa de volta
    para `&sect=`. Comparar só uma das formas fazia a guarda descartar o href que ela mesma
    acabou de injetar, matando uma nota legítima com motivo `link_fora_do_pool`."""
    link = (link or "").strip()
    return {_norm_link(link), _norm_link(html.escape(link, quote=True))}


def _descarte(campo, headline, source_id, motivo, detalhe=""):
    return {"campo": campo, "headline": headline, "source_id": source_id,
            "motivo": motivo, "detalhe": detalhe}


def _como_id(valor):
    """Aceita 3 e "3" (o modelo alterna), recusa o resto. None se não for id."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int):
        return valor
    if isinstance(valor, str) and valor.strip().lstrip("-").isdigit():
        return int(valor.strip())
    return None


def bind_links(content, pool):
    """Injeta o href de cada bloco copiando o `link` do item de pauta que ele aponta.

    Devolve (blocos, descartes). Campo AUSENTE não é descarte: é edição curta, que passou
    a ser permitida. Bloco PRESENTE que não prova de onde veio é descartado, porque foi
    exatamente assim que item sem fonte virou e-mail enviado (MAR-483)."""
    by_id = {_como_id(c.get("id")): c for c in pool if _como_id(c.get("id")) is not None}
    blocos, descartes, usados = [], [], set()
    for campo in BLOCK_FIELDS:
        bloco = content.get(campo)
        if not isinstance(bloco, dict):
            continue
        headline = _texto(bloco.get("headline"))
        sid = _como_id(bloco.get("source_id"))
        if not headline.strip():
            # o template imprime a headline num <h2>/<h3> fixo: vazia, o e-mail sai com um
            # título em branco em cima da nota, e nenhuma outra guarda olha esse campo.
            descartes.append(_descarte(campo, "", sid, "headline_vazia"))
            continue
        if sid is None:
            descartes.append(_descarte(campo, headline, bloco.get("source_id"),
                                       "source_id_ausente"))
            continue
        item = by_id.get(sid)
        if item is None:
            descartes.append(_descarte(campo, headline, sid, "source_id_fora_do_pool"))
            continue
        if sid in usados:
            # duas notas da mesma matéria sairiam com o MESMO link e procedência limpa:
            # a edição pareceria ter 5 fontes tendo uma só.
            descartes.append(_descarte(campo, headline, sid, "source_id_repetido"))
            continue
        link = (item.get("link") or "").strip()
        if not link:
            descartes.append(_descarte(campo, headline, sid, "item_sem_link",
                                       item.get("title", "")))
            continue
        corpo = bloco.get("corpo") or ""
        marcas = LINK_MARK_RE.findall(corpo)
        if not marcas:
            descartes.append(_descarte(campo, headline, sid, "sem_marcador_de_link"))
            continue
        if len(marcas) > 1:
            descartes.append(_descarte(campo, headline, sid, "marcadores_de_link_demais",
                                       f"{len(marcas)} marcadores"))
            continue
        href = html.escape(link, quote=True)
        corpo = LINK_MARK_RE.sub(
            lambda m: f'<strong><a href="{href}">{m.group(1)}</a></strong>', corpo, count=1)
        usados.add(sid)
        bloco_ok = {"campo": campo, "headline": headline, "corpo": corpo,
                    "source_id": sid, "source": item.get("source", ""),
                    "link": link, "titulo_fonte": item.get("title", "")}
        if "tema" in item:
            # Só quando a campanha tem temas: sem eles, a procedência sai com as chaves de
            # antes, e o índice de publicados lê a ausência como "sem tema".
            bloco_ok["tema"] = item.get("tema") or ""
        blocos.append(bloco_ok)
    return blocos, descartes


def enforce_provenance(blocos, pool):
    """Rede de segurança: o prompt proíbe <a>, mas se o Escritor escrever um assim mesmo,
    o destino tem que estar na pauta do dia. Mede procedência, não formatação: link que
    ESTÁ no pool passa, senão a guarda recusaria tudo e pareceria estar funcionando."""
    permitidos = set()
    for c in pool:
        if (c.get("link") or "").strip():
            permitidos |= _formas(c["link"])
    ok, descartes = [], []
    for b in blocos:
        fora = [h for h in _hrefs(b["corpo"]) if _norm_link(h) not in permitidos]
        if fora:
            descartes.append(_descarte(b["campo"], b["headline"], b["source_id"],
                                       "link_fora_do_pool", fora[0][:200]))
        else:
            ok.append(b)
    return ok, descartes


def recompose(content, blocos):
    """Recoloca os blocos sobreviventes nos primeiros campos e recorta o sumário.

    O sumário é posicional (item 1 = manchete, item 2 = secundária 1...), então só dá para
    recortá-lo quando o tamanho bate com o número de blocos entregues. Quando não bate, ele
    volta como veio e o validate() recusa: adivinhar a correspondência publicaria chamada
    de um item em cima de outro."""
    novo = {k: v for k, v in content.items() if k not in BLOCK_FIELDS}
    novo["cabecalho"] = _texto(content.get("cabecalho"))
    novo["titulo_edicao"] = _texto(content.get("titulo_edicao"))
    entregues = [c for c in BLOCK_FIELDS if isinstance(content.get(c), dict)]
    sumario = content.get("sumario")
    sumario = [_texto(s) for s in sumario] if isinstance(sumario, list) else []
    for i, b in enumerate(blocos):
        novo[BLOCK_FIELDS[i]] = {"headline": _texto(b["headline"]), "corpo": b["corpo"],
                                 "source_id": b["source_id"]}
    if len(sumario) == len(entregues):
        pos = {campo: i for i, campo in enumerate(entregues)}
        novo["sumario"] = [sumario[pos[b["campo"]]] for b in blocos]
    elif len(sumario) > len(entregues) and len(blocos) == len(entregues):
        # Sumário mais longo que as notas, sem nenhum descarte: o excedente está no fim (o
        # sumário é escrito na ordem das notícias) e cortar é melhor que perder uma edição
        # de procedência limpa por um item sobrando.
        novo["sumario"] = sumario[:len(blocos)]
    else:
        novo["sumario"] = sumario
    return novo


def apply_provenance(content, pool):
    """bind -> enforce -> recompose. Devolve (content, provenance)."""
    blocos, d1 = bind_links(content, pool)
    blocos, d2 = enforce_provenance(blocos, pool)
    descartes = d1 + d2
    novo = recompose(content, blocos)
    # `titulo_edicao` é o ASSUNTO do e-mail e o H1 da página, e foi escrito para a manchete.
    # Se ela caiu, outra notícia subiu para o topo e o assunto passa a prometer matéria que
    # não está dentro: o mesmo dano da MAR-483 entrando pela porta do lado. A headline da
    # manchete que sobrou é menos trabalhada como chamada, mas é verdadeira.
    titulo_substituido = False
    if blocos and any(d["campo"] == "manchete" for d in descartes):
        novo["titulo_edicao"] = novo["manchete"]["headline"]
        titulo_substituido = True
    prov = {"pool_size": len(pool), "publicados": len(blocos),
            "titulo_substituido": titulo_substituido,
            "itens": [{"campo": BLOCK_FIELDS[i], "source_id": b["source_id"],
                       "source": b["source"], "link": b["link"],
                       "titulo_fonte": b["titulo_fonte"],
                       **({"tema": b["tema"]} if "tema" in b else {})}
                      for i, b in enumerate(blocos)],
            "descartados": descartes}
    return novo, prov


# ------------------------------------------------------------------ checagem de link
def _http_status(url, timeout):
    """(status, url_final) seguindo redirecionamento. Isolado para o teste trocar."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.geturl()
    except urllib.error.HTTPError as e:  # 404/403 são resposta, não falha do instrumento
        return e.code, e.url or url


def check_links(itens, timeout=8):
    """Confere os links publicados e REGISTRA o resultado. Não bloqueia nada.

    Motivo de não bloquear: publisher que barra IP de datacenter devolve 403 para link
    legítimo, e o broker já tem esse caso com Business of Fashion. Um veto por HTTP
    derrubaria item honesto justamente nos dias de pool curto. Suspeita é raiz de domínio
    (link sem caminho de matéria) e 4xx que não seja 403."""
    # BRT (via _agora_brt): checked_at é persistido no mesmo JSON que meta["edition_date"]
    # (ver main()). UTC aqui, ao lado de uma data em BRT, faria o horário do check parecer
    # do dia seguinte.
    rel = {"checked_at": _agora_brt().isoformat(timespec="seconds"),
           "itens": [], "sem_path": [], "suspeitos": []}
    for it in itens:
        campo, link = it.get("campo", ""), (it.get("link") or "")
        sem_path = not urllib.parse.urlsplit(link).path.strip("/")
        linha = {"campo": campo, "link": link, "status": None, "final_url": "",
                 "erro": "", "sem_path": sem_path}
        try:
            linha["status"], linha["final_url"] = _http_status(link, timeout)
        except Exception as exc:  # noqa: BLE001 — rede caída não vira acusação de link
            linha["erro"] = f"{type(exc).__name__}: {exc}"[:200]
        rel["itens"].append(linha)
        if sem_path:
            rel["sem_path"].append(campo)
        st = linha["status"]
        morto = st is not None and 400 <= st < 500 and st != 403
        if sem_path or morto:
            rel["suspeitos"].append({"campo": campo, "link": link, "status": st,
                                     "motivo": "raiz_de_dominio" if sem_path else "http_4xx"})
    return rel


def relata_descartes(provenance):
    """Imprime o que foi descartado e por quê, em stdout E stderr.

    O stderr não é redundância: quando validate() derruba o script, `_run_script` anexa
    apenas `proc.stderr` ao RuntimeError que vira `health.last_error`, então o motivo
    impresso só em stdout some justamente no caso em que ele importa."""
    for d in provenance.get("descartados") or []:
        linha = f"  DESCARTADO {d['campo']} ({d['motivo']}): {d['headline']}"
        print(linha)
        print(linha, file=sys.stderr)
    if provenance.get("titulo_substituido"):
        aviso = "  AVISO: a manchete original caiu; o assunto virou a headline da manchete nova"
        print(aviso)
        print(aviso, file=sys.stderr)
    redigidos = provenance.get("publicados", 0) + len(provenance.get("descartados") or [])
    print(f"Itens com fonte confirmada: {provenance.get('publicados', 0)} de {redigidos} redigidos")


def _diagnostico(provenance):
    """Diz ONDE olhar quando a edição é recusada. Sem isto a mensagem sugeria ampliar a
    janela de dias, que é o conselho errado no caso mais provável: pauta cheia e o Escritor
    ignorando a marcação do prompt."""
    motivos = [d.get("motivo") for d in ((provenance or {}).get("descartados") or [])]
    if not motivos:
        return "Nenhuma nota foi redigida: veja a resposta do modelo."
    do_prompt = {"sem_marcador_de_link", "marcadores_de_link_demais", "source_id_ausente"}
    if set(motivos) <= do_prompt:
        return (f"Todos os {len(motivos)} descartes são de marcação ({', '.join(sorted(set(motivos)))}): "
                f"o Escritor não seguiu o prompt. NÃO é escassez de pauta, não adianta mexer em --days.")
    return f"Motivos dos {len(motivos)} descartes: {', '.join(sorted(set(motivos)))}."


def validate(content, provenance=None, campos=None):
    # `campos` no fim e com default: a assinatura de antes é chamada com um e dois
    # posicionais na suíte, e ela é o gabarito do comportamento sem formato.
    """Recusa a edição em vez de publicar item sem fonte. O generate falhando é o que
    impede o envio: run_daily encadeia research -> generate -> send, e a exceção para
    antes do send.

    A contagem de blocos vem ANTES dos campos obrigatórios de propósito: com zero blocos a
    `manchete` também some, e a mensagem "sem os campos: ['manchete']" mandava procurar JSON
    quebrado do modelo em vez do motivo real."""
    blocos = [c for c in BLOCK_FIELDS if isinstance(content.get(c), dict)]
    if len(blocos) < MIN_BLOCOS:
        sys.exit(f"Só {len(blocos)} item(ns) com fonte confirmada, e o piso é {MIN_BLOCOS}. "
                 f"Edição NÃO publicada. {_diagnostico(provenance)}")
    missing = [f for f in (campos or REQUIRED_FIELDS) if f not in content]
    if missing:
        sys.exit(f"Conteúdo gerado sem os campos: {missing}")
    if blocos != BLOCK_FIELDS[:len(blocos)]:
        sys.exit(f"Blocos fora de ordem depois do corte: {blocos}")
    if not isinstance(content.get("sumario"), list) or len(content["sumario"]) != len(blocos):
        sys.exit(f"Sumário com {len(content.get('sumario') or [])} itens para "
                 f"{len(blocos)} notícia(s). Sem alinhamento, a chamada iria no item errado.")


# ------------------------------------------- bloco de fechamento (PROD-4409, 3/3)
def fechamento_cfg():
    """Lê config/fechamento.json, que o orchestrator escreve só no generate (é ele quem baixa
    o catálogo). NUNCA levanta: ausente ou podre é bloco desligado."""
    try:
        doc = json.loads((CONFIG / "fechamento.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return doc if isinstance(doc, dict) else None


def _com_utm(url, utm, data):
    """Acrescenta os parâmetros do modelo de UTM à query que o link já tem. `{data}` vira a
    data da edição. Parâmetro de mesmo nome que já estava no link é substituído."""
    partes = urllib.parse.urlsplit(url)
    extra = urllib.parse.parse_qsl((utm or "").replace("{data}", data or ""),
                                   keep_blank_values=True)
    nomes = {k for k, _ in extra}
    atual = [(k, v) for k, v in urllib.parse.parse_qsl(partes.query, keep_blank_values=True)
             if k not in nomes]
    return urllib.parse.urlunsplit(partes._replace(query=urllib.parse.urlencode(atual + extra)))


def escolhe_fechamento(fech, provenance, pool):
    """Escolhe o link do bloco "Leia também na mK", sem chamada de modelo.

    None quando o bloco está desligado (nada a registrar). Senão, {"saiu": True, ...} com o
    link, ou {"saiu": False, "motivo": ...}, que vai para o estado e o health da edição.

    Ordem: tema da manchete; se nenhum item do catálogo tem esse tema, o tema da nota
    publicada de maior score. Dentro do tema, o primeiro item do catálogo (na ordem em que o
    time publica) que não saiu em edição recente. Sem igualdade de tema, não sai: melhor
    vazio do que forçado."""
    if not isinstance(fech, dict) or not fech.get("ligado"):
        return None
    catalogo = fech.get("catalogo")
    if catalogo is None:
        return {"saiu": False, "motivo": fech.get("erro") or "catalogo_ausente"}
    if not catalogo:
        return {"saiu": False, "motivo": "catalogo_vazio"}
    itens = (provenance or {}).get("itens") or []
    if not any(i.get("tema") for i in itens):
        return {"saiu": False, "motivo": "edicao_sem_tema"}
    score_por_id = {c.get("id"): c.get("score", 0) or 0 for c in (pool or [])}
    candidatos = []
    if itens[0].get("tema"):
        candidatos.append(("manchete", itens[0]["tema"]))
    com_tema = [i for i in itens if i.get("tema")]
    maior = max(com_tema, key=lambda i: score_por_id.get(i.get("source_id"), 0))
    if not candidatos or maior["tema"] != candidatos[0][1]:
        candidatos.append(("maior_score", maior["tema"]))
    recentes = set(fech.get("links_recentes") or [])
    so_recentes = False
    for origem, tema in candidatos:
        do_tema = [c for c in catalogo if tema in (c.get("temas") or [])]
        livres = [c for c in do_tema if c.get("url") not in recentes]
        if livres:
            c = livres[0]
            return {"saiu": True, "titulo_bloco": fech.get("titulo") or "Leia também na mK",
                    "titulo": c.get("titulo", ""), "tipo": c.get("tipo", ""),
                    "url_base": c.get("url", ""), "tema": tema, "origem": origem,
                    "url": _com_utm(c.get("url", ""), fech.get("utm"), fech.get("data"))}
        so_recentes = so_recentes or bool(do_tema)
    return {"saiu": False, "motivo": "so_links_recentes" if so_recentes
            else "sem_tema_no_catalogo"}


def _resumo_editorial(temas, variedade, regras=None):
    """O que estava em vigor nesta edição, para o estado: lido depois por quem pergunta por
    que uma nota caiu ou subiu. None quando a campanha não tem temas nem regras."""
    if not temas and not regras:
        return None
    out = {"temas": list(temas or []), **(variedade or {})}
    if regras:
        out["regras"] = list(regras)
    return out


def build_md(content, meta):
    """Front-matter (lido pelo send_zma.py) + corpo legível dos 5 drops."""
    fm = {
        "subject": meta["subject"],
        "title_html": meta["subject"],
        "edition_label": meta["edition_label"],
        "edition_date": meta["edition_date"],
        "list_name": meta["list_name"],
    }
    out = ["---"]
    for k, v in fm.items():
        out.append(f'{k}: "{str(v).replace(chr(34), chr(39))}"')
    out.append("---")
    out.append("")
    out.append(content["cabecalho"])
    out.append("")
    out.append("Hoje no Drop:")
    for i, s in enumerate(content["sumario"], 1):
        out.append(f"{i}. {s}")
    out.append("")
    for field, label in [("manchete", "Manchete"), ("secundaria_1", "Secundária 1"),
                         ("secundaria_2", "Secundária 2"), ("sinal_1", "Sinal 1"),
                         ("sinal_2", "Sinal 2")]:
        bloco = content.get(field)
        if not isinstance(bloco, dict):
            continue  # edição curta: o bloco não existe, e isso agora é legítimo
        out.append(f"{label}: {bloco['headline']}")
        out.append(strip_html(bloco["corpo"]))
        out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="Geração de conteúdo WooW! Daily Drops")
    ap.add_argument("--edition", required=True, help="rótulo da edição, ex: 2026-w25")
    ap.add_argument("--date", default=None, help='data por extenso; default = hoje (pt-BR)')
    ap.add_argument("--no-classify", action="store_true", help="pula o filtro de território")
    ap.add_argument("--skip-link-check", action="store_true",
                    help="não bate HTTP nos links publicados (a checagem só registra)")
    args = ap.parse_args()

    env = load_env(BASE)
    nl_cfg = load_yaml("newsletter.yaml")
    gcfg = nl_cfg["gemini"]
    key = env.get(gcfg["api_key_env"])
    if not key:
        sys.exit(f"{gcfg['api_key_env']} não está no .envmk")

    research_path = CONTENT / f"{args.edition}.research.json"
    if not research_path.exists():
        sys.exit(f"Não encontrei {research_path}. Rode research.py primeiro (Checkpoint 1).")
    candidates = json.loads(research_path.read_text(encoding="utf-8"))
    if not candidates:
        sys.exit("research.json está vazio. Sem candidatos para gerar conteúdo.")
    for i, c in enumerate(candidates):
        c["id"] = i  # id estável para o LLM referenciar sem reecoar o item inteiro

    # BRT (via _agora_brt): este texto vai direto para o prompt do Escritor
    # ("DATA DA EDIÇÃO: ..."). Em UTC, geração às 22h30 BRT já escreveria no corpo da
    # edição a data do dia seguinte.
    edition_date = args.date or ptbr_date(_agora_brt())

    print(f"Candidatos: {len(candidates)}")
    if args.no_classify:
        in_territory = candidates
    else:
        in_territory = classify(gcfg, key, load_prompt("classify.md"), candidates)
        print(f"No território: {len(in_territory)}")
    if not in_territory:
        sys.exit("Nenhum candidato passou no classificador. Revise a pauta ou amplie a janela.")

    editorial = editorial_cfg()
    temas = _slugs(editorial.get("temas"))
    regras = _regras_validas(editorial.get("regras"))
    prompt_score = (load_prompt("score.md") + secao_temas(editorial.get("temas"))
                    + secao_regras(regras))
    scored = score(gcfg, key, prompt_score, in_territory, temas=temas)
    pool, variedade = aplica_variedade(scored, temas, editorial.get("variedade"),
                                       editorial.get("historico_temas"),
                                       gcfg.get("pool_to_writer", 8))
    print(f"Pontuados: {len(scored)} | enviados ao Escritor: {len(pool)}")
    if variedade:
        for p in variedade["penalizados"]:
            print(f"  TEMA REPETIDO {p['tema']}: {p['de']} -> {p['para']} (id {p['id']})")
        if variedade["cortados_pelo_teto"]:
            print(f"  Fora do pool pelo teto por tema: {len(variedade['cortados_pelo_teto'])}")
        if variedade["relaxada"]:
            print("  AVISO: pauta concentrada num tema; o pool completou o piso acima do teto")
    top = pool[0]
    print(f"Top score: {top.get('score')} — {top.get('title', '')[:70]}")

    fmt = formato_cfg()
    if fmt != FORMATO_DEFAULT:
        print(f"Formato: {fmt['prompt_write']} + {fmt['template']}")
    content = write_edition(gcfg, key, load_prompt(fmt["prompt_write"]), pool, edition_date)
    content, provenance = apply_provenance(content, pool)
    relata_descartes(provenance)
    validate(content, provenance, fmt["campos_obrigatorios"])

    links = None
    if not args.skip_link_check:
        links = check_links(provenance["itens"])
        for s in links["suspeitos"]:
            print(f"  ATENÇÃO {s['campo']}: {s['motivo']} ({s['status']}) {s['link']}")

    fechamento = escolhe_fechamento(fechamento_cfg(), provenance, pool)
    if fechamento:
        print(f"Leia também: {fechamento.get('titulo') if fechamento['saiu'] else 'não saiu'}"
              f" ({fechamento.get('tema') or fechamento.get('motivo')})")

    deliv = nl_cfg["delivery"]
    meta = {
        "subject": content["titulo_edicao"],
        "edition_label": f"Edição {args.edition}",
        # BRT (via _agora_brt), não UTC: é este valor que o orchestrator lê como carimbo da
        # edição, e a trava de repetição recorta a janela de memória por ele
        # (_resolve_edition_date). Em UTC, geração entre 21h e 23h59 BRT carimba o dia
        # seguinte, a véspera cai fora da janela e a repetição de 1 dia volta inteira.
        "edition_date": _agora_brt().strftime("%Y-%m-%d"),
        "list_name": deliv["list_name"],
        "from_email": deliv["from_email"],
        "from_name": deliv["from_name"],
        "topic_id": deliv["topic_id"],
    }

    CONTENT.mkdir(exist_ok=True)
    json_path = CONTENT / f"{args.edition}.json"
    md_path = CONTENT / f"{args.edition}.md"
    # generated_at fica no mesmo objeto que meta["edition_date"]: BRT (via _agora_brt) nos
    # dois evita um registro com metade das datas num fuso e metade no outro.
    json_path.write_text(json.dumps(
        {"edition": args.edition, "generated_at": _agora_brt().isoformat(),
         "meta": meta, "content": content, "provenance": provenance,
         "editorial": _resumo_editorial(temas, variedade, regras),
         "fechamento": fechamento,
         "link_check": {k: links[k] for k in ("checked_at", "sem_path", "suspeitos")}
         if links else None}, ensure_ascii=False, indent=2), encoding="utf-8")
    if links:  # relatório completo à parte; o _persist_content leva tudo p/ o GCS
        (CONTENT / f"{args.edition}.links.json").write_text(
            json.dumps(links, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(build_md(content, meta), encoding="utf-8")

    usage_path = CONTENT / f"{args.edition}.usage.json"
    step_by_model = {
        gcfg["model_classify"]: "classify",
        gcfg["model_score"]: "score",
        gcfg["model_write"]: "write",
    }
    usage_out = {}
    for model, u in USAGE.items():
        usage_out[step_by_model.get(model, model)] = u
    if usage_path.exists():
        prev = json.loads(usage_path.read_text(encoding="utf-8"))
        prev.update(usage_out); usage_out = prev
    usage_path.write_text(json.dumps(usage_out, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"OK conteúdo: {json_path.name} + {md_path.name}")
    print(f"Subject: {content['titulo_edicao']}")
    print("Checkpoint 2 (HTML+mídias) e Checkpoint 3 (disparo) são passos seguintes.")


if __name__ == "__main__":
    main()
