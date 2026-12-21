#!/usr/bin/env python3
"""woow.py — CLI da skill woow-news. Renderiza a gaveta e dirige o pipeline via broker.

Uso:
  python scripts/woow.py status
  python scripts/woow.py queue
  python scripts/woow.py metrics
  python scripts/woow.py run --edition 2026-06-17 [--stage research|generate|send]
  python scripts/woow.py add-pauta --edition 2026-06-17 --title "..." --content "..." --link "..."
  python scripts/woow.py sync
  python scripts/woow.py list-lists
  python scripts/woow.py create-list --name "Time mK Daily Drops" --emails-file team.txt
  python scripts/woow.py set-list --list-key <KEY>   # ou --name "Time mK Daily Drops"
  python scripts/woow.py create-campaign --edition 2026-07-01 --type manual_html \
      --html campanha.html --subject "..." --preheader "..." --list-key <KEY> [--campanha daily-drops]
  python scripts/woow.py list-senders
  python scripts/woow.py set-sender --from-email patrick@metakosmos.com.br --from-name "WooW!"
  python scripts/woow.py set-html --edition 2026-07-01 --html novo.html
  python scripts/woow.py versions
  python scripts/woow.py release --notes "fontes RSS viraram autosservico"
  python scripts/woow.py sources list [--campanha daily-drops] | test [--name "Fast Company"]
  python scripts/woow.py sources add --name "Retail Dive" --url https://www.retaildive.com/feeds/news/
  python scripts/woow.py sources set-url --name "Fast Company" --url https://www.fastcompany.com/latest/rss
  python scripts/woow.py sources enable | disable | remove --name "E-Commerce Brasil"
  python scripts/woow.py curadoria list
  python scripts/woow.py curadoria criar --campanha woow-beauty [--nome "..."] [--copiar-de daily-drops]
  python scripts/woow.py curadoria set [--campanha X] [--janela 14] [--titulo relatorio|on|off]
  python scripts/woow.py curadoria status | historico [--campanha X] [--dias 14]
  python scripts/woow.py curadoria bloquear --link URL [--campanha X] [--motivo "..."]
  python scripts/woow.py curadoria liberar --link URL [--campanha X]
  python scripts/woow.py curadoria remover --campanha woow-beauty
  python scripts/woow.py curadoria rebuild
  python scripts/woow.py schedule status [--campanha X]
  python scripts/woow.py schedule set --time 10:00 --days diario [--until 2026-07-07] [--campanha X]
  python scripts/woow.py schedule on | off [--campanha X]
  python scripts/woow.py schedule auto-send on | off [--campanha X]
  python scripts/woow.py campanha temas [--add SLUG --descricao "..." | --remover SLUG] [--campanha X]
  python scripts/woow.py campanha temas --relatorio [--semanas 4] [--campanha X]
  python scripts/woow.py campanha variedade [--max-por-edicao 2] [--janela 7] [--limite 2] [--penalidade 15]
  python scripts/woow.py campanha regras [--add "texto" --pontos 10 | --editar r1 [--texto] [--pontos] | --remover r1]
  python scripts/woow.py campanha fechamento [--ligar|--desligar] [--catalogo URL] [--titulo "..."] [--utm "..."] [--conferir]
  python scripts/woow.py campanha fechamento --subir-catalogo catalogo.json [--campanha X]
"""
import argparse, json, re, sys
from collections import Counter
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import broker_client as bc  # noqa: E402

STAGE_GLYPH = {"sent": "✓ Enviado   ", "ready": "◷ Pronto    ", "generated": "○ Gerado    ",
               "researched": "○ Pesquisado", "empty": "— Vazio     "}

# Campanha padrão do broker. Existe aqui só para a renderização saber o que NÃO precisa
# dizer: `status` roda todo dia e não vai gastar uma chamada a /curadoria para descobrir
# que a edição é do Daily Drops. Quem decide a padrão continua sendo o broker.
CAMPANHA_PADRAO = "daily-drops"

# A régua do id da edição, espelhando `state_manager.EDITION_RE`. Duplicada porque o CLI é um
# script solto que não importa o broker — mesma razão pela qual `CAMPANHA_PADRAO` está aqui.
# A AUTORIDADE é o broker: isto serve só para a renderização saber ler a data de um id
# composto, nunca para decidir a qual campanha uma edição pertence (isso vem do campo
# `campanha` que a queue já traz).
_EDITION_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?--)?(\d{4}-\d{2}-\d{2})")


def _data_do_id(edition):
    """Data que o id CARREGA, ou "" quando ele não carrega nenhuma (`2026-wNN`, `webinar-*`)."""
    m = _EDITION_RE.fullmatch(edition or "")
    return m.group(1) if m else ""


# Abaixo disto, "0 publicada(s)" diz mais sobre o tamanho da memória do que sobre a fonte.
# A procedência que alimenta o índice só existe desde 02/09/2026, então no início toda fonte
# de publicação esparsa aparece com zero, e a acusação "NUNCA PUBLICOU" mais o conselho de
# desativar caem em fonte saudável. Desativar fonte encolhe a pauta, e a pauta tem piso de 3
# blocos no generate: era conselho acionável para quebrar a edição.
MEMORIA_CURTA_EDICOES = 20


def cmd_status(_):
    q = bc.queue()
    # Agrupado por campanha desde a v1.8.0. Numa lista só, ordenada pelo id, a edição de uma
    # campanha nova cai depois de TODAS as datas nuas (`'w' > '2'` em ASCII) e o operador
    # lê a fila da diária inteira antes de achar a dele.
    por_campanha = {}
    for e in q["editions"]:
        por_campanha.setdefault(e.get("campanha") or CAMPANHA_PADRAO, []).append(e)
    for i, (campanha, linhas) in enumerate(sorted(por_campanha.items())):
        titulo = ("WooW! Daily Drops — Gaveta" if campanha == CAMPANHA_PADRAO
                  else f"{campanha} — Gaveta")
        print(("\n" if i else "") + titulo + "\n" + "━" * max(len(titulo), 26))
        _render_gaveta(linhas)
    print()
    c = Counter(e["stage"] for e in q["editions"])
    print(f"Cobertura: {c.get('ready',0)} pronto · {c.get('generated',0)} gerado · "
          f"{c.get('researched',0)} pesquisado · {c.get('sent',0)} enviado")


def _render_gaveta(linhas):
    for e in linhas:
        glyph = STAGE_GLYPH.get(e["stage"], e["stage"])
        bits = []
        if e.get("open_rate"):
            bits.append(f"open {round(e['open_rate']*100)}%")
        if e.get("html_versions", 0) > 1:
            bits.append(f"{e['html_versions']} versões HTML")
        # Procedência (MAR-483): edição com menos de 5 itens é legítima, mas quem opera
        # precisa ver que houve descarte e por qual motivo procurar no queue.
        if e.get("itens") is not None and e["itens"] < 5:
            bits.append(f"{e['itens']} itens")
        if e.get("descartados"):
            motivos = ", ".join(e.get("motivos") or []) or "motivo não registrado"
            bits.append(f"{e['descartados']} descartado(s): {motivos}")
        # Barrado é o oposto de descartado: o item nem chegou a virar bloco, porque já
        # tinha saído. Sem esta linha, a edição curta parecia dia fraco de notícia.
        if e.get("barrados"):
            bits.append(f"{e['barrados']} barrado(s) por repetição")
        if e.get("links_suspeitos"):
            bits.append(f"⚠ {e['links_suspeitos']} link(s) suspeito(s)")
        print(f"{glyph} {e['edition']}   {e.get('date',''):10}   {'  ·  '.join(bits)}")


def cmd_queue(_):
    import json
    print(json.dumps(bc.queue(), ensure_ascii=False, indent=2))


def cmd_metrics(a):
    r = bc.metrics(getattr(a, "campanha", None))
    if r.get("campanha"):
        print(f"Campanha: {r['campanha']}\n")
    if not r["editions"]:
        print("Nenhuma edição enviada ainda nesse recorte.")
        return
    for e in r["editions"]:
        m, cost = e.get("metrics", {}), e.get("cost", {})
        print(f"{e['edition']} — {e.get('subject','')}")
        print(f"  open {m.get('open_rate')} · click {m.get('click_rate')} · bounce {m.get('bounce_rate')}"
              f" · custo R$ {round(cost.get('total_brl',0),2)}")


def _render_research(r):
    """Checkpoint 1: a pauta mais o que a curadoria tirou dela.

    O que foi barrado sai FORA do summary porque o summary é cortado no broker, e o dia
    de muitos barrados é justamente o dia em que o corte comeria o que interessa.

    O summary sai INTEIRO. Ele já chega cortado em 4000 pelo `run_stage`; cortar de novo em
    2000 aqui derrubava a pauta da tela a partir de 10 barrados. Subir o corte sozinho NÃO
    resolvia, só movia o limiar para 20: quem empurrava a pauta para fora era o orçamento da
    seção de barrados dentro do .md, e é lá que está o conserto (`_ORCAMENTO_BARRADOS`)."""
    print(r.get("summary", ""))
    if r.get("barrados"):
        campanha = r.get("campanha") or CAMPANHA_PADRAO
        print(f"\nCuradoria ({campanha}): {r['barrados']} item(ns) fora da pauta por já terem saído")
        for it in (r.get("barrados_itens") or [])[:10]:
            quando = it.get("publicado_date") or it.get("publicado_em") or ""
            titulo = it.get("titulo") or ""
            # Uma chave só, de propósito. Aceitar `source` como alternativa faria o CLI
            # continuar bonito no dia em que o broker mudasse o nome do campo, e a
            # divergência só apareceria como coluna zerada em outro lugar.
            fonte = it.get("fonte") or "?"
            # O motivo não é enfeite: item barrado por TÍTULO carrega um link que NÃO está
            # na memória, e sem dizer isso o operador vai procurar esse link no histórico e
            # não achar, e concluir que a trava está errada.
            por_titulo = it.get("motivo") == "titulo"
            marca = " (por título ≈, não por URL)" if por_titulo else ""
            print(f"  · {titulo[:58]}  [{fonte}]{marca}"
                  + (f" — saiu em {quando}" if quando else ""))
        if len(r.get("barrados_itens") or []) > 10:
            print(f"  ... e mais {len(r['barrados_itens']) - 10}")
    # Quantos vieram da camada de título decide a frase seguinte. Dizer "não barrou" com a
    # camada em `on` seria mentir para quem acabou de ver a pauta encolher.
    barrou_por_titulo = sum(1 for it in (r.get("barrados_itens") or [])
                            if it.get("motivo") == "titulo")
    if barrou_por_titulo:
        print(f"\n{barrou_por_titulo} desses saíram pela camada de TÍTULO "
              "(`curadoria set --titulo relatorio` volta a só reportar).")
    elif r.get("parecidos"):
        print(f"\n{r['parecidos']} título(s) parecido(s) com o que já saiu — relatório, não barrou.")
    if r.get("alerta"):
        print(f"\n⚠ {r['alerta']}")
        print("  Saídas: add-pauta para injetar matéria na mão, curadoria set --janela N")
        print("  para encurtar a janela, ou --janela 0 para desligar a trava da campanha.")


def cmd_run(a):
    if a.stage:
        r = bc.run(a.edition, a.stage)
        # research tem renderização própria: o dict cru despejava barrados_itens inteiro.
        if a.stage == "research":
            _render_research(r)
        else:
            print(r)
        return
    r = bc.run(a.edition, "research")
    _render_research(r)
    if input("\nAdicionar pauta manual? [s/N] ").strip().lower() == "s":
        print("Use: python scripts/woow.py add-pauta --edition", a.edition, "--title ... --content ...")
        return
    g = bc.run(a.edition, "generate")
    print(f"\nPreview: {g.get('preview_url')}\nCusto estimado: R$ {g.get('cost_brl')}")
    if input("\nDisparar agora? [s/N] ").strip().lower() == "s":
        print(bc.run(a.edition, "send"))
    else:
        print("Edição em 'ready' (não enviada).")


def cmd_add_pauta(a):
    print(bc.add_pauta(a.edition, {"title": a.title, "content": a.content, "link": a.link}))


def cmd_sync(_):
    print(bc.sync())


def _read_emails(csv, file):
    raw = Path(file).read_text(encoding="utf-8") if file else (csv or "")
    if not raw:
        sys.exit("Forneça --emails \"a@x,b@x\" ou --emails-file caminho.txt")
    out, seen = [], set()
    for tok in raw.replace(",", "\n").splitlines():
        e = tok.strip().strip(",").strip()
        if e and "@" in e and e.lower() not in seen:
            seen.add(e.lower()); out.append(e)
    if not out:
        sys.exit("Nenhum email válido (precisa de '@').")
    return out


def cmd_list_lists(_):
    r = bc.list_lists()
    active = (r.get("active") or {})
    akey = active.get("list_key")
    print("Listas ZMA  (→ = alvo do envio diário)\n" + "━" * 38)
    for it in r.get("lists", []):
        mark = "→ " if it["listkey"] == akey else "  "
        cnt = f"{it.get('count','?')} cont." if it.get("count") is not None else ""
        print(f"{mark}{(it['listname'] or '')!r:34} {cnt:9} {it['listkey']}")
    print(f"\nAlvo atual do envio diário: {active.get('list_name')!r} ({active.get('source')})")


def cmd_create_list(a):
    emails = _read_emails(a.emails, a.emails_file)
    print(f"Criar a lista ZMA {a.name!r} com {len(emails)} contato(s)?")
    if input("[s/N] ").strip().lower() != "s":
        print("Cancelado."); return
    r = bc.create_list(a.name, emails, a.description)
    if r.get("listkey"):
        print(f"OK lista criada — listkey: {r['listkey']} ({r.get('count')} contatos)")
        print(f"Para apontar a news diária pra ela: "
              f"python scripts/woow.py set-list --list-key {r['listkey']}")
    else:
        print(r)


def cmd_set_list(a):
    if not a.list_key and not a.name:
        sys.exit("Forneça --list-key KEY ou --name \"Nome da lista\"")
    r = bc.list_lists()
    lists = r.get("lists", [])
    if a.list_key:
        match = next((x for x in lists if x["listkey"] == a.list_key), None)
    else:
        match = next((x for x in lists if (x["listname"] or "").strip() == a.name.strip()), None)
    if not match:
        sys.exit("Lista não encontrada no ZMA. Rode: python scripts/woow.py list-lists")
    cur = (r.get("active") or {})
    cnt = f" ({match.get('count')} contatos)" if match.get("count") is not None else ""
    print(f"Alvo atual : {cur.get('list_name')!r}")
    print(f"Novo alvo  : {(match['listname'] or '').strip()!r}{cnt}")
    alvo = getattr(a, "campanha", None) or CAMPANHA_PADRAO
    print(f"Campanha   : {alvo}")
    print(f"\nTrocar o destinatário do envio da campanha {alvo!r} para esta lista?")
    if input("[s/N] ").strip().lower() != "s":
        print("Cancelado."); return
    r = bc.set_active_list(match["listkey"], match["listname"],
                           getattr(a, "campanha", None))
    print(f"Lista da campanha {r.get('campanha')!r}: {r.get('active_list_name') or r.get('active_list_key')}")


_DAYNAMES = ["seg", "ter", "qua", "qui", "sex", "sab", "dom"]  # 0=seg .. 6=dom


def _parse_days(s):
    s = (s or "").strip().lower()
    if s in ("diario", "diária", "diaria", "todos", "*"):
        return [0, 1, 2, 3, 4, 5, 6]
    if s in ("util", "uteis", "úteis", "semana"):
        return [0, 1, 2, 3, 4]
    out = []
    for tok in s.replace(";", ",").split(","):
        t = tok.strip()[:3]
        if t in _DAYNAMES:
            out.append(_DAYNAMES.index(t))
    if not out:
        sys.exit("--days inválido. Use 'diario', 'util' ou nomes: seg,ter,qua,qui,sex,sab,dom")
    return sorted(set(out))


def _fmt_days(weekdays):
    wd = sorted(weekdays or [])
    if wd == [0, 1, 2, 3, 4, 5, 6]:
        return "todos os dias"
    if wd == [0, 1, 2, 3, 4]:
        return "dias úteis (seg-sex)"
    return ", ".join(_DAYNAMES[d] for d in wd) if wd else "(nenhum)"


def _render_schedule(s):
    # O cabeçalho nomeia a campanha porque a agenda deixou de ser uma só. Sem isto, um
    # `schedule on` que caiu na padrão por engano é indistinguível na tela de um que ligou a
    # campanha que o operador queria.
    campanha = s.get("campanha") or CAMPANHA_PADRAO
    print(f"Agendamento — campanha {campanha}\n" + "━" * 33)
    print(f"Estado   : {'LIGADO' if s.get('enabled') else 'desligado'}")
    print(f"Horário  : {s.get('send_time')} BRT")
    print(f"Dias     : {_fmt_days(s.get('weekdays'))}")
    print(f"Modo     : {'AUTO-SEND (dispara sozinho)' if s.get('auto_send') else 'revisão (gera, não dispara)'}")
    if s.get("until"):
        print(f"Janela   : até {s.get('until')}")
    if s.get("last_run_date"):
        print(f"Último run: {s.get('last_run_date')}")
    try:
        active = (bc.list_lists().get("active") or {})
        print(f"Alvo     : {active.get('list_name')!r} ({active.get('source')})")
    except Exception:  # noqa: BLE001 — alvo é informativo; não trava o status
        pass
    if not s.get("enabled"):
        sufixo = "" if campanha == CAMPANHA_PADRAO else f" --campanha {campanha}"
        print(f"\nPara ligar: python scripts/woow.py schedule on{sufixo}")


def cmd_schedule_status(a):
    _render_schedule(bc.get_schedule(getattr(a, "campanha", None)))


def _cfg_campanha(a, cfg=None):
    """Toda escrita de agenda carrega a campanha-alvo. Omitida, o broker usa a padrão e
    RESPONDE em qual gravou — enquanto só existir a padrão o efeito é o de sempre, e quem
    tem mais de uma precisa ver o alvo antes de descobrir pela newsletter que não saiu."""
    cfg = dict(cfg or {})
    if getattr(a, "campanha", None):
        cfg["campanha"] = a.campanha
    return cfg


def cmd_schedule_set(a):
    cfg = {}
    if a.time is not None:
        cfg["send_time"] = a.time
    if a.days is not None:
        cfg["weekdays"] = _parse_days(a.days)
    if a.until is not None:
        cfg["until"] = a.until or None
    if not cfg:
        sys.exit("Informe ao menos --time, --days ou --until.")
    s = bc.set_schedule(_cfg_campanha(a, cfg))
    print("Agendamento atualizado.\n")
    _render_schedule(s)


def cmd_schedule_on(a):
    print("Agendamento LIGADO.\n")
    _render_schedule(bc.set_schedule(_cfg_campanha(a, {"enabled": True})))


def cmd_schedule_off(a):
    print("Agendamento desligado.\n")
    _render_schedule(bc.set_schedule(_cfg_campanha(a, {"enabled": False})))


def cmd_schedule_autosend(a):
    if a.mode == "on":
        print("AUTO-SEND liga o disparo SEM revisão humana: no horário, a News vai pra")
        print("lista-alvo automaticamente, sem ninguém conferir o preview antes.")
        try:
            active = (bc.list_lists().get("active") or {})
            print(f"Alvo atual do envio: {active.get('list_name')!r}")
        except Exception:  # noqa: BLE001
            pass
        if input("\nLigar auto-send? [s/N] ").strip().lower() != "s":
            print("Cancelado."); return
        print("\nAUTO-SEND ligado.\n")
        _render_schedule(bc.set_schedule(_cfg_campanha(a, {"auto_send": True})))
    else:
        print("AUTO-SEND desligado (volta ao modo revisão).\n")
        _render_schedule(bc.set_schedule(_cfg_campanha(a, {"auto_send": False})))


def auditar_imagens(html):
    """Lista os problemas de `src` que o Zoho Campaigns resolve calado: ele reescreve para o
    CDN só a imagem que consegue ingerir e deixa `src` vazio nas outras, sem erro no import.
    Medido no teste de 02/11/2026 da newsletter What's New: 9 de 14 imagens sumiram, e as 9
    eram exatamente as de nome com espaço ou acento (%20, %C3..). Devolve [(src, motivo)]."""
    import re
    from urllib.parse import urlsplit, unquote
    achados = []
    for m in re.finditer(r"<img\b[^>]*>", html, flags=re.I):
        tag = m.group(0)
        sm = re.search(r"\bsrc\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", tag, flags=re.I)
        if not sm:
            achados.append(("(sem src)", "tag <img> sem src"))
            continue
        src = (sm.group(1) if sm.group(1) is not None else sm.group(2)).strip()
        if not src:
            achados.append(("(vazio)", "src vazio"))
        elif src.lower().startswith("data:"):
            achados.append((src[:40] + "...", "data: URI (o Zoho não ingere)"))
        elif not src.lower().startswith("https://"):
            achados.append((src, "não é https absoluto (caminho local, relativo ou http)"))
        else:
            nome = unquote(urlsplit(src).path.rsplit("/", 1)[-1])
            if re.search(r"[^\x21-\x7e]", nome):  # espaço ou fora do ASCII visível
                achados.append((src, f"nome de arquivo {nome!r} com espaço ou acento (o Zoho descarta)"))
            elif nome.lower().endswith(".svg"):
                achados.append((src, "SVG (o Zoho não ingere; use PNG)"))
    return achados


def _avisar_imagens(html, origem):
    """Imprime o relatório e devolve True se há problema. Não bloqueia sozinho: quem chama
    pergunta antes de subir."""
    achados = auditar_imagens(html)
    if not achados:
        return False
    print(f"⚠ {len(achados)} imagem(ns) em {origem} que o Zoho Campaigns vai descartar no import "
          "(o e-mail sai com o espaço da imagem vazio):")
    for src, motivo in achados:
        print(f"  - {motivo}\n    {src}")
    print("  Correção: renomear o arquivo sem espaço nem acento (ex.: mk-fashion.png), subir de novo "
          "no CMS e trocar o src.\n")
    return True


def cmd_auditar_html(a):
    html = Path(a.html).read_text(encoding="utf-8")
    if _avisar_imagens(html, a.html):
        sys.exit(1)
    print(f"{a.html}: todas as imagens com src https de nome simples.")


def cmd_create_campaign(a):
    edition = a.edition
    # `--campanha` (qual newsletter recorrente, e portanto qual regra de curadoria a edição
    # herda) é ortogonal a `--type` (qual pipeline roda). Omitido, o broker usa a padrão.
    extra = {"campanha": a.campanha} if a.campanha else None
    # A EDIÇÃO É A QUE O BROKER DEVOLVE, não a que o operador digitou. Desde a v1.8.0
    # `--edition <data> --campanha <slug>` COMPÕE `<slug>--<data>` no broker, e reusar
    # `a.edition` daqui para baixo faz todo passo seguinte bater na edição do Daily Drops
    # daquele dia. No `news_auto` isso sai como instrução copiável errada; no `manual_html`
    # é perda de dado: a edição alvo é `news_auto`, o `run generate` cai no pipeline
    # automático e DESCARTA o html e o subject, com 200 e sem log nenhum.
    # `or edition` porque broker anterior à v1.8.0 pode não devolver o campo.
    if a.type == "news_auto":
        r = bc.create_campaign(edition, "news_auto", extra)
        edition = r.get("edition") or edition
        print(f"Campanha {edition!r} registrada como news_auto (stage {r.get('stage')}).")
        print(f"Curadoria: herda a regra da campanha {(r.get('campanha') or CAMPANHA_PADRAO)!r}.")
        print(f"Rode o pipeline: python scripts/woow.py run --edition {edition}")
        return
    # manual_html: sobe HTML pronto + copy, publica, mostra preview e pergunta se dispara
    if not a.html or not a.subject:
        sys.exit("manual_html exige --html arquivo.html e --subject \"...\"")
    html = Path(a.html).read_text(encoding="utf-8")
    if not html.strip():
        sys.exit(f"Arquivo HTML vazio: {a.html}")
    if _avisar_imagens(html, a.html) and input("Subir mesmo assim? [s/N] ").strip().lower() != "s":
        sys.exit("Cancelado. Corrija as imagens e rode de novo.")
    r = bc.create_campaign(edition, "manual_html", extra)
    edition = r.get("edition") or edition
    g = bc.run(edition, "generate", {"html": html, "subject": a.subject,
                                     "preheader": a.preheader or "", "list_key": a.list_key})
    print(f"Campanha manual {edition!r} pronta.")
    print(f"Assunto : {a.subject}")
    print(f"Preview : {g.get('preview_url')}")
    if a.list_key:
        print(f"Lista   : {a.list_key} (override por campanha)")
    print("\nConfira o preview no navegador antes de disparar.")
    if input("\nDisparar agora? [s/N] ").strip().lower() == "s":
        print(bc.run(edition, "send"))
    else:
        print(f"Campanha em 'ready' (não enviada). Para disparar depois: "
              f"python scripts/woow.py run --edition {edition} --stage send")


def _sender_verified(senders_resp, email):
    """True se `email` consta como verificado na resposta do /senders (listagem ZMA ou,
    se indisponível, allowlist configurada)."""
    email = (email or "").strip().lower()
    senders = senders_resp.get("senders")
    if senders:
        return email in {(s.get("email") or "").strip().lower() for s in senders if s.get("verified")}
    allow = senders_resp.get("verified_senders") or []
    return email in {e.strip().lower() for e in allow}


def cmd_list_senders(_):
    r = bc.get_senders()
    active = (r.get("active") or {})
    print("Senders ZMA  (✓ = verificado)\n" + "━" * 29)
    senders = r.get("senders")
    if senders:
        for s in senders:
            print(f"{'✓' if s.get('verified') else '·'} {s.get('email')}")
    else:
        print("(ZMA não expôs a listagem; usando allowlist configurada)")
        for e in (r.get("verified_senders") or []):
            print(f"✓ {e}")
        if r.get("note"):
            print(f"nota: {r['note']}")
    print(f"\nRemetente ativo do envio: {active.get('from_email')!r} ({active.get('source')})")


def cmd_set_sender(a):
    try:
        sr = bc.get_senders()
    except Exception:  # noqa: BLE001 — verificação é informativa; não trava a troca
        sr = {}
    cur = (sr.get("active") or {})
    verified = _sender_verified(sr, a.from_email)
    print(f"Remetente atual: {cur.get('from_email')!r}")
    print(f"Novo remetente : {a.from_email!r}" + (f" — {a.from_name}" if a.from_name else ""))
    if not verified:
        print(f"\n⚠ {a.from_email} NÃO consta como Sender verificado no ZMA.")
        print("  Se não estiver verificado no painel ZMA, o disparo falha com erro 6610.")
    alvo = getattr(a, "campanha", None) or CAMPANHA_PADRAO
    print(f"Campanha       : {alvo}")
    print(f"\nTrocar o REMETENTE dos envios da campanha {alvo!r}?")
    if input("[s/N] ").strip().lower() != "s":
        print("Cancelado."); return
    r = bc.set_sender(a.from_email, a.from_name, getattr(a, "campanha", None))
    print(f"Remetente da campanha {r.get('campanha')!r}: {r.get('active_from_email')}")
    if r.get("warning"):
        print(f"⚠ {r['warning']}")


def cmd_set_html(a):
    html = Path(a.html).read_text(encoding="utf-8")
    if not html.strip():
        sys.exit(f"Arquivo HTML vazio: {a.html}")
    if _avisar_imagens(html, a.html) and input("Republicar mesmo assim? [s/N] ").strip().lower() != "s":
        sys.exit("Cancelado. Corrija as imagens e rode de novo.")
    r = bc.set_html(a.edition, html)
    print(f"HTML da edição {a.edition!r} republicado.")
    print(f"Preview: {r.get('preview_url')}")
    if r.get("versions"):
        print(f"Versões no histórico: {r['versions']} (visíveis no painel)")
    if r.get("warning"):
        print(f"⚠ {r['warning']}")


# ------------------------------------------------------------------- fontes (feeds RSS)
def _fmt_last_test(lt):
    if not lt:
        return "sem teste"
    quando = (lt.get("at") or "")[5:16].replace("T", " ")
    if lt.get("status") == "ok":
        return f"ok · {lt.get('found', 0)} itens · {quando}"
    return f"ERRO · {(lt.get('error') or 'falhou')[:44]}"


def _print_report(report):
    print(f"{'Fonte':26} {'Itens':>6} {'Janela':>7}  Status")
    print("─" * 74)
    for r in report:
        err = r.get("error")
        print(f"{(r.get('source') or '')[:26]:26} {r.get('found', 0):>6} {r.get('kept', 0):>7}  "
              f"{'ok' if not err else 'erro: ' + str(err)[:38]}")
    ruins = [r for r in report if r.get("error")]
    print(f"\n{len(report) - len(ruins)}/{len(report)} fonte(s) ok. Medido de dentro do broker, que é de")
    print("onde a pesquisa baixa os feeds — pode diferir do que você vê no navegador.")


def _memoria_curta(edicoes):
    """A memória é curta demais para "0 publicadas" acusar a fonte?"""
    return isinstance(edicoes, int) and 0 <= edicoes < MEMORIA_CURTA_EDICOES


def _fmt_contribuicao(f, edicoes=None):
    """O que a fonte entregou de verdade, não se o feed responde.

    `publicadas` ausente é o terceiro resultado: o broker não conseguiu calcular a
    contribuição (memória ilegível, por exemplo). Não é o mesmo que zero, e chamar de
    zero acusaria de inútil uma fonte que ninguém mediu.

    `edicoes` é o alcance da memória. Zero publicadas com memória curta é dado sobre a
    memória, não sobre a fonte, e a frase muda para dizer isso."""
    pub = f.get("publicadas")
    if pub is None:
        return "contribuição não medida"
    barradas = f.get("barradas") or 0
    if pub:
        txt = f"{pub} publicada(s) · {f.get('materias', pub)} matéria(s)"
    elif not f.get("enabled", True):
        txt = "0 publicada(s) (desativada)"  # desativada não publicar não é achado
    elif _memoria_curta(edicoes):
        txt = f"0 publicada(s) nas {edicoes} edição(ões) que a memória alcança"
    else:
        txt = "⚠ NUNCA PUBLICOU nesta campanha"
    return txt + (f" · {barradas} barrada(s)" if barradas else "")


def cmd_sources_list(a):
    r = bc.get_sources(campanha=a.campanha)
    feeds = r.get("feeds", [])
    edicoes = r.get("edicoes_na_memoria")
    sel = r.get("selecao") or {}
    recorte = sel.get("modo") == "lista"
    legenda = ("(✓ = entra nesta campanha · ✗ = ativa mas fora da seleção · · = desativada)"
               if recorte else "(✓ = ativa)")
    print(f"WooW! Daily Drops — Fontes da pesquisa  {legenda}\n" + "━" * 51)
    for f in feeds:
        if not f.get("enabled", True):
            mark = "·"
        elif recorte and f.get("entra") is False:
            # Ativa no cadastro global, fora da seleção desta campanha. Sem distinguir dos
            # dois outros estados, o operador lê "ativa" e espera pauta que nunca vem.
            mark = "✗"
        else:
            mark = "✓"
        print(f"{mark} {(f.get('source') or '')[:24]:24} {_fmt_last_test(f.get('last_test'))}")
        print(f"    {_fmt_contribuicao(f, edicoes)}")
        print(f"    {f.get('url')}")
        if f.get("note"):
            print(f"    nota: {f['note']}")
    ativas = len([f for f in feeds if f.get("enabled", True)])
    print(f"\n{ativas} ativa(s) de {len(feeds)} · origem: {r.get('source')}")
    if r.get("campanha"):
        ref = f" · barradas medidas em {r['edicao_referencia']}" if r.get("edicao_referencia") else ""
        print(f"Contribuição da campanha {r['campanha']!r}{ref}")
    # Fonte ativa que nunca publicou é o achado que a lista antiga escondia: ela responde,
    # passa no teste e mesmo assim não entrega pauta nenhuma. Repetido no rodapé porque é
    # decisão de operador (trocar ou desativar), não detalhe de linha.
    # `or "(sem nome)"` e não um filtro: feed sem `source` é justamente o que merece
    # aparecer, e sem a guarda o join estourava TypeError depois de já ter impresso a lista
    # inteira, deixando o operador com um traceback no lugar do rodapé.
    mudas = [f.get("source") or "(sem nome)" for f in feeds
             if f.get("enabled", True) and f.get("publicadas") == 0]
    if mudas and _memoria_curta(edicoes):
        print(f"{len(mudas)} fonte(s) ativa(s) sem publicação nas {edicoes} edição(ões) que a "
              f"memória alcança: {', '.join(mudas)}")
        print("  Memória curta: ainda NÃO é motivo para desativar. Confira de novo quando ela crescer.")
    elif mudas:
        print(f"⚠ {len(mudas)} fonte(s) ativa(s) sem nenhuma publicação: {', '.join(mudas)}")
        print("  Ativa e sem entregar pauta: considere 'sources test', trocar a URL ou desativar.")
    if r.get("set_by"):
        print(f"Última edição: {r['set_by']} em {r.get('set_at')}")
    if r.get("tested_at"):
        print(f"Último teste : {r.get('tested_at')}")


def cmd_sources_test(a):
    print("Baixando os feeds de dentro do broker...\n")
    r = bc.test_sources(**({"source": a.name} if a.name else {}))
    _print_report(r.get("report", []))


def _probe(nome, url):
    """Testa a URL no broker antes de gravar e devolve (report, last_test)."""
    print(f"Testando {url} de dentro do broker...\n")
    report = bc.test_sources(url=url, source=nome).get("report", [])
    _print_report(report)
    res = report[0] if report else {}
    return res, {"status": "erro" if res.get("error") else "ok", "found": res.get("found", 0),
                 "kept": res.get("kept", 0), "error": res.get("error")}


def cmd_sources_add(a):
    res, lt = _probe(a.name, a.url)
    if res.get("error"):
        print("\n⚠ A fonte não respondeu do broker. Cadastrar assim deixa ela na lista sem trazer pauta.")
    print(f"\nCadastrar {a.name!r} como fonte da pesquisa?")
    if input("[s/N] ").strip().lower() != "s":
        print("Cancelado."); return
    r = bc.set_sources("add", source=a.name, url=a.url, note=a.note, last_test=lt)
    print(f"OK — {r['active']} fonte(s) ativa(s). Vale já na próxima pesquisa, sem redeploy.")


def cmd_sources_set_url(a):
    res, _ = _probe(a.name, a.url)
    if res.get("error"):
        print("\n⚠ A URL nova também não respondeu do broker.")
    print(f"\nTrocar a URL da fonte {a.name!r}?")
    if input("[s/N] ").strip().lower() != "s":
        print("Cancelado."); return
    r = bc.set_sources("set-url", source=a.name, url=a.url)
    print(f"OK — URL de {r['source']!r} atualizada.")


def cmd_sources_enable(a):
    r = bc.set_sources("enable", source=a.name)
    print(f"{r['source']!r} ativada — {r['active']} fonte(s) ativa(s).")


def cmd_sources_disable(a):
    r = bc.set_sources("disable", source=a.name)
    print(f"{r['source']!r} desativada — {r['active']} fonte(s) ativa(s).")


def cmd_sources_remove(a):
    print(f"Remover {a.name!r} da lista de fontes?")
    print("(para tirar da pesquisa mas manter cadastrada, use 'sources disable')")
    if input("[s/N] ").strip().lower() != "s":
        print("Cancelado."); return
    r = bc.set_sources("remove", source=a.name)
    print(f"Removida — {r['active']} fonte(s) ativa(s).")


# ------------------------------------------------- curadoria (a regra é da campanha)
# `curadoria` governa a REGRA de uma campanha recorrente; `create-campaign` e `set-html`
# governam UMA edição. Nomes parecidos, coisas diferentes, e é aqui que o operador erra.
TITULO_EXPLICA = {"relatorio": "relatorio (mede e reporta, não barra)",
                  "on": "on (barra também por título parecido)",
                  "off": "off (nem mede)"}


def _confirma(pergunta="[s/N] "):
    return input(pergunta).strip().lower() == "s"


def _fmt_janela(dias):
    if not dias:
        return "0 dia(s) — TRAVA DESLIGADA: a campanha aceita repetir matéria"
    return f"{dias} dia(s) — matéria enviada fica fora da pauta por {dias} dia(s)"


def _regra_atual(campanha=None):
    """Regra em vigor, já resolvendo a campanha padrão quando ninguém passou --campanha.

    Resolver aqui, e não deixar o broker resolver, é o que permite mostrar ao operador o
    estado ANTES de ele confirmar: sem isto, a confirmação seria às cegas."""
    doc = bc.get_curadoria()
    default = doc.get("default") or CAMPANHA_PADRAO
    slug = campanha or default
    campanhas = doc.get("campanhas") or {}
    if slug not in campanhas:
        sys.exit(f"Campanha não encontrada: {slug!r}. "
                 f"Rode: python scripts/woow.py curadoria list")
    return slug, campanhas[slug], default


def _print_regra(c, prefixo="    "):
    janela, titulo = c.get("janela_dias"), c.get("titulo_modo")
    print(f"{prefixo}janela {janela} dia(s) · título {titulo} · "
          f"memória {c.get('memoria_links', 0)} link(s) em {c.get('memoria_edicoes', 0)} edição(ões)")
    bloq, livres = len(c.get("bloqueados") or []), len(c.get("liberados") or [])
    if bloq or livres:
        print(f"{prefixo}{bloq} bloqueio(s) manual(is) · {livres} liberação(ões)")
    if not janela:
        print(f"{prefixo}⚠ janela 0: esta campanha aceita repetir matéria já enviada")


def cmd_curadoria_list(_):
    r = bc.get_curadoria()
    default = r.get("default") or CAMPANHA_PADRAO
    campanhas = r.get("campanhas") or {}
    print("WooW! — Curadoria por campanha  (★ = padrão)\n" + "━" * 44)
    for slug, c in sorted(campanhas.items()):
        print(f"{'★' if slug == default else ' '} {slug:24} {c.get('nome') or ''}")
        _print_regra(c)
    print(f"\n{len(campanhas)} campanha(s). Edição sem --campanha herda {default!r}.")
    print("A regra é da CAMPANHA; a edição herda. Não existe ajuste por edição.")


def cmd_curadoria_criar(a):
    r = bc.set_curadoria("criar", campanha=a.campanha, nome=a.nome, copiar_de=a.copiar_de)
    slug = r.get("campanha")
    nova = (r.get("campanhas") or {}).get(slug, {})
    print(f"Campanha {slug!r} criada" + (f" — {nova['nome']}" if nova.get("nome") else "") + ".")
    if a.copiar_de:
        print(f"Regra copiada de {a.copiar_de!r} (sem os bloqueios e liberações de lá).")
    _print_regra(nova)
    print("\nPara uma edição herdar esta regra:")
    print(f"  python scripts/woow.py create-campaign --edition <ID> --campanha {slug}")


def cmd_curadoria_set(a):
    if a.janela is None and a.titulo is None:
        sys.exit("Informe ao menos --janela N ou --titulo relatorio|on|off.")
    slug, regra, default = _regra_atual(a.campanha)
    print(f"Campanha : {slug}" + (" (padrão)" if slug == default else ""))
    if a.janela is not None:
        print(f"Janela   : {regra.get('janela_dias')} dia(s)  ->  {a.janela} dia(s)")
    if a.titulo is not None:
        print(f"Título   : {regra.get('titulo_modo')}  ->  {a.titulo}")
    if a.janela == 0:
        # Kill switch: é a única mudança de regra que reabre o defeito que a trava fechou,
        # então é a única que pede confirmação.
        print("\n⚠ JANELA 0 DESLIGA A TRAVA DE REPETIÇÃO NESTA CAMPANHA.")
        print("  Matéria já enviada volta a poder sair de novo, inclusive no dia seguinte.")
        # O número vive em DOIS lugares que o CI trata de forma diferente: aqui e na
        # SKILL.md. Só este é preso por teste (test_curadoria_cli.py), então mudar a
        # SKILL.md sozinha deixa os dois divergentes e o CI passa verde, e foi exatamente
        # o que aconteceu na v1.8.0 (issue #18). Ao atualizar, mude os três juntos.
        print("  Foi essa a situação medida antes da trava: 40 links repetidos em 36")
        print("  edições, em 51 pares, quase todos com 1 ou 2 dias de intervalo.")
        print("  Bloqueio manual continua valendo; a memória, não.")
        if not _confirma("\nDesligar a trava de repetição desta campanha? [s/N] "):
            print("Cancelado."); return
    r = None
    if a.janela is not None:
        r = bc.set_curadoria("janela", campanha=a.campanha, janela_dias=a.janela)
    if a.titulo is not None:
        r = bc.set_curadoria("titulo", campanha=a.campanha, titulo_modo=a.titulo)
    print("\nRegra atualizada.")
    _print_regra((r.get("campanhas") or {}).get(r.get("campanha"), {}))


def _ultima_edicao(linhas, slug):
    """A edição mais recente da campanha, POR DATA. Devolve None se não houver nenhuma.

    Não é `linhas[-1]`. A queue vem ordenada por CHAVE (`rows.sort(key=r["edition"])` no
    `state_manager`), e o bucket tem 9 edições cuja chave não é data e que nasceram antes do
    campo `campanha` existir, logo são lidas como a padrão: `webinar-*`, `2026-wNN`,
    `teste-remetente-*`. Como 'w' e 't' > '2' em ASCII e chave de data começa sempre com '2',
    `webinar-ultima-chamada` era a última para sempre, e o `curadoria status` respondia
    "Última pesquisa: webinar-ultima-chamada / sem registro de barrados (pesquisa anterior à
    trava)" no dia em que a trava barrou. É a frase que responde "a trava ligou?".

    Medido em produção em 2026-09-11: a pesquisa barrou 4 itens e esta linha dizia zero.

    Chave que não resolve em data fica FORA em vez de usar hoje como padrão: dar hoje às
    cinco edições de webinar as colocaria empatadas em primeiro lugar, que é o mesmo defeito
    por outra porta. Empate de data: ganha aquela cuja CHAVE é a data, que é a diária.
    Espelha `contribuicao_por_fonte` no broker, que resolve o mesmo problema para o
    `sources list`."""
    candidatas = []
    for e in linhas:
        if (e.get("campanha") or CAMPANHA_PADRAO) != slug or e.get("stage") == "empty":
            continue
        ed = e.get("edition") or ""
        # `_data_do_id`, não um fullmatch de data solto: desde a v1.8.0 o id composto
        # `<slug>--<data>` também CARREGA a data. Com o teste antigo, `chave_e_data` virava
        # False para toda edição de campanha não-padrão, a escolha passava a depender só do
        # campo `date`, e o `curadoria status` da campanha nova voltava a não achar a última
        # pesquisa — o mesmo defeito que 19b747e consertou, entrando pela outra porta.
        data_do_id = _data_do_id(ed)
        chave_e_data = bool(data_do_id)
        data = data_do_id or (e.get("date") or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data):
            continue
        candidatas.append((data, chave_e_data, ed, e))
    return max(candidatas)[3] if candidatas else None


def cmd_curadoria_status(a):
    """O comando que responde 'por que essa matéria não apareceu na edição de hoje'."""
    slug, regra, default = _regra_atual(a.campanha)
    nome = f" ({regra['nome']})" if regra.get("nome") else ""
    print(f"WooW! — Curadoria de {slug}{nome}\n" + "━" * 48)
    print(f"Janela        : {_fmt_janela(regra.get('janela_dias'))}")
    modo = regra.get("titulo_modo")
    print(f"Camada título : {TITULO_EXPLICA.get(modo, modo)}")
    print(f"Memória       : {regra.get('memoria_links', 0)} link(s) de "
          f"{regra.get('memoria_edicoes', 0)} edição(ões) enviada(s)")

    ult = _ultima_edicao(bc.queue().get("editions") or [], slug)
    if ult:
        print(f"\nÚltima pesquisa: {ult['edition']} ({ult.get('stage')})")
        if ult.get("barrados") is None:
            print("  sem registro de barrados (pesquisa anterior à trava)")
        else:
            print(f"  {ult['barrados']} item(ns) barrado(s) por já terem saído")
        if ult.get("barrados"):
            # A quebra por fonte só existe quando houve barrado; sem isto, o comando
            # pagaria uma chamada a /sources todo dia para imprimir nada.
            src = bc.get_sources(campanha=slug)
            porf = [(f.get("source"), f.get("barradas") or 0) for f in (src.get("feeds") or [])]
            porf = sorted([x for x in porf if x[1]], key=lambda x: -x[1])
            if porf:
                print("  por fonte: " + " · ".join(f"{s} {n}" for s, n in porf))
            print("  título a título, o detalhe sai no run --stage research")

    bloq = regra.get("bloqueados") or []
    if bloq:
        print("\nBloqueio manual (vale mesmo com a janela em 0):")
        for b in bloq[:10]:
            print(f"  {b.get('link')}" + (f"  — {b['motivo']}" if b.get("motivo") else ""))
    for livre in (regra.get("liberados") or [])[:10]:
        print(f"\nLiberado à mão (pode repetir): {livre.get('link')}")

    dias = regra.get("janela_dias") or 0
    if not dias:
        print("\n⚠ Janela 0: nada está sendo barrado por repetição nesta campanha.")
        return
    links = (bc.get_publicados(campanha=slug, dias=dias).get("links") or [])
    print(f"\nJá saiu nos últimos {dias} dia(s) — é esta lista que barra:")
    if not links:
        print("  (nada: a memória está vazia nessa janela)")
    for e in links[:15]:
        quando = e.get("date") or e.get("edition") or ""
        print(f"  {quando:10}  {(e.get('source') or '')[:18]:18} {(e.get('titulo') or e.get('link') or '')[:44]}")
    if len(links) > 15:
        print(f"  ... e mais {len(links) - 15}. Lista inteira: curadoria historico --dias {dias}")


def cmd_curadoria_historico(a):
    r = bc.get_publicados(campanha=a.campanha, dias=a.dias)
    links = r.get("links") or []
    print(f"WooW! — Já publicado em {r.get('campanha')}  "
          f"(janela da trava: {r.get('janela_dias')} dia(s))\n" + "━" * 60)
    for e in links:
        quando = e.get("date") or e.get("edition") or ""
        print(f"{quando:10}  {(e.get('source') or '')[:18]:18} {(e.get('titulo') or '')[:44]}")
        print(f"            {e.get('link')}")
    recorte = f" Recorte: últimos {a.dias} dia(s)." if a.dias else ""
    print(f"\n{len(links)} link(s) de {r.get('edicoes', 0)} edição(ões) enviada(s).{recorte}")
    print(f"{len(r.get('bloqueados') or [])} bloqueio(s) manual(is) · "
          f"{len(r.get('liberados') or [])} liberação(ões).")


def _estado_do_link(regra, link):
    b = next((x for x in (regra.get("bloqueados") or []) if x.get("link") == link), None)
    if b:
        return "bloqueado por " + (b.get("por") or "?") + (f" — {b['motivo']}" if b.get("motivo") else "")
    if any(x.get("link") == link for x in (regra.get("liberados") or [])):
        return "liberado à mão (hoje pode repetir)"
    return "sem marca manual (segue só a janela)"


def cmd_curadoria_bloquear(a):
    slug, regra, _default = _regra_atual(a.campanha)
    print(f"Campanha : {slug}")
    print(f"Link     : {a.link}")
    print(f"Atual    : {_estado_do_link(regra, a.link)}")
    print("Novo     : bloqueado" + (f" — {a.motivo}" if a.motivo else ""))
    print("\nBloqueio não expira e vale mesmo com a janela em 0: este link não volta")
    print("à pauta desta campanha até alguém rodar 'curadoria liberar'.")
    if not _confirma():
        print("Cancelado."); return
    r = bc.set_curadoria("bloquear", campanha=a.campanha, link=a.link, motivo=a.motivo)
    n = len(((r.get("campanhas") or {}).get(r.get("campanha"), {})).get("bloqueados") or [])
    print(f"Bloqueado — {n} bloqueio(s) manual(is) em {r.get('campanha')!r}.")


def cmd_curadoria_liberar(a):
    slug, regra, _default = _regra_atual(a.campanha)
    print(f"Campanha : {slug}")
    print(f"Link     : {a.link}")
    print(f"Atual    : {_estado_do_link(regra, a.link)}")
    print("Novo     : liberado")
    print("\nLiberar tira o link da memória E do bloqueio: ele pode voltar à pauta")
    print("mesmo já tendo saído nos últimos dias.")
    if not _confirma():
        print("Cancelado."); return
    r = bc.set_curadoria("liberar", campanha=a.campanha, link=a.link)
    n = len(((r.get("campanhas") or {}).get(r.get("campanha"), {})).get("liberados") or [])
    print(f"Liberado — {n} liberação(ões) em {r.get('campanha')!r}.")


def cmd_curadoria_remover(a):
    slug, regra, default = _regra_atual(a.campanha)
    if slug == default:
        sys.exit(f"{slug!r} é a campanha padrão e não pode ser removida.")
    print(f"Remover a REGRA de curadoria da campanha {slug!r}"
          + (f" ({regra['nome']})" if regra.get("nome") else "") + "?")
    _print_regra(regra, prefixo="  ")
    # O texto antigo dizia que as edições da campanha "passam a cair na regra da padrão".
    # Desde a v1.8.0 isso não acontece mais, porque o broker RECUSA remover campanha que
    # tenha edição gravada: aviso que descreve um efeito impossível ensina o operador a não
    # ler o aviso.
    print("\nA memória do que já saiu nessa campanha NÃO é apagada aqui.")
    print("Campanha com edição gravada é recusada pelo broker: nesse caso use")
    print(f"  python scripts/woow.py campanha desativar --campanha {slug}")
    if not _confirma():
        print("Cancelado."); return
    r = bc.set_curadoria("remover", campanha=a.campanha)
    print(f"Removida — restam {len(r.get('campanhas') or {})} campanha(s).")


def cmd_curadoria_rebuild(_):
    print("Reconstrói a memória do que já foi publicado, lendo os states das edições")
    print("enviadas. O índice é 100% derivado: nada se perde, tudo se recalcula.")
    print("Comando de ADMIN (david@).")
    if not _confirma("\nReconstruir agora? [s/N] "):
        print("Cancelado."); return
    r = bc.rebuild_publicados()
    for slug, n in sorted((r.get("campanhas") or {}).items()):
        print(f"  {slug:24} {n} link(s)")
    print(f"\n{len(r.get('campanhas') or {})} campanha(s) reindexada(s).")


# ------------------------------------------------------ versao da skill e anuncio
def _fmt_quando(iso):
    return (iso or "")[:16].replace("T", " ")


def cmd_versions(_):
    from config import local_version, is_outdated
    r = bc.get_clients()
    pub = r.get("published", "")
    local = local_version()
    print("WooW! skill — versões\n" + "━" * 22)
    print(f"Nesta máquina      : {local or '(desconhecida)'}")
    print(f"Publicada no broker: {pub}")
    rel = r.get("release") or {}
    if rel.get("version") == pub and rel.get("notes"):
        print(f"O que mudou        : {rel['notes']}")
    clients = r.get("clients") or {}
    atrasados = r.get("atrasados")
    fora = {x["email"] for x in atrasados} if atrasados is not None else None
    if clients:
        print("\nQuem usou a skill  (! = atrasado)")
        for email, info in sorted(clients.items()):
            # a marca vem da lista do broker, não de uma segunda conta aqui: assim tabela e
            # rodapé não podem discordar. O is_outdated só entra no ramo do operador, que
            # não recebe a lista e só tem a própria linha.
            atras = (email in fora) if fora is not None else is_outdated(info.get("version"), pub)
            print(f" {'!' if atras else ' '} {email:34} {info.get('version') or '?':9} {_fmt_quando(info.get('last_seen'))}")
    if atrasados is not None:
        nunca = [x for x in atrasados if x.get("nunca_chamou")]
        if not atrasados:
            print("\nTodo mundo em dia.")
        else:
            print(f"\n{len(atrasados)} atrasado(s):")
            for x in atrasados:
                estado = "nunca chamou o broker" if x.get("nunca_chamou") else \
                    f"{x.get('version') or 'sem versão'} · visto {_fmt_quando(x.get('last_seen'))}"
                print(f"  · {x['email']:34} {estado}")
            if nunca:
                print(f"  ({len(nunca)} nunca chamou: pode estar em versão antiga ou nem usar a skill)")
    elif r.get("atrasados_total") is not None:
        print(f"\n{r['atrasados_total']} atrasado(s) no time (tabela completa só para admin).")


def cmd_release(a):
    """Grava a nota da versão publicada e devolve o texto de anúncio pronto para o Slack.
    O broker não posta sozinho por decisão: quem cola é uma pessoa."""
    from config import local_version
    r = bc.get_clients()
    if r.get("atrasados") is None:  # só admin recebe a lista completa; /admin/release é ADMIN_ONLY
        sys.exit("release é comando de admin (david@). Peça a ele para publicar a nota.")
    pub = r.get("published", "")
    local = local_version()
    print(f"Versão publicada no broker: {pub}")
    if local and local != pub:
        print(f"⚠ Esta máquina está em {local}. A nota é sobre a PUBLICADA ({pub}).")
    print(f"Nota: {a.notes}")
    print("\nGravar essa nota? (ela aparece no aviso de quem está desatualizado)")
    if input("[s/N] ").strip().lower() != "s":
        print("Cancelado."); return
    bc.set_release(a.notes)
    atrasados = r.get("atrasados") or []
    print("\n" + "━" * 60)
    print(f"*WooW! skill v{pub} no ar*")
    print(a.notes)
    print("Para atualizar: `/plugin marketplace update mk-skills`")
    if atrasados:
        quem = ", ".join(
            f"{x['email'].split('@')[0]}@ ({'nunca abriu a skill' if x.get('nunca_chamou') else (x['version'] or 'versão antiga')})"
            for x in atrasados)
        print(f"Ainda não atualizaram: {quem}")
    print("━" * 60)
    print("Copie o bloco acima e cole no Slack.")


# ============================================================== grupo `campanha` (v1.8.0)
# O grupo `curadoria` da v1.7.0 continua funcionando como alias: ele é o que está escrito na
# SKILL.md instalada nas máquinas do time, e quebrar um comando publicado para renomeá-lo
# custaria mais do que carregar dois nomes por uma versão. O aviso é do mesmo tipo do aviso
# de versão: avisa, não bloqueia.
_AVISO_CURADORIA = ("[!] `curadoria` virou `campanha` na v1.8.0. O comando antigo continua "
                    "funcionando; o novo mostra os cinco eixos de config juntos.")


def _avisa_nome_novo(a):
    if getattr(a, "_grupo_antigo", False):
        print(_AVISO_CURADORIA, file=sys.stderr)


def cmd_campanha_fontes(a):
    """Seleção de fontes da campanha. `--usar` escolhe, `--todas` volta ao default."""
    if a.todas and a.usar:
        sys.exit("Use --todas OU --usar \"A,B\", não os dois.")
    if not a.todas and a.usar is None:
        sys.exit("Informe --usar \"Glossy,Modern Retail\" ou --todas.")
    if a.todas:
        r = bc.set_campanha("fontes", campanha=a.campanha, modo="todas")
    else:
        nomes = [n.strip() for n in a.usar.split(",") if n.strip()]
        r = bc.set_campanha("fontes", campanha=a.campanha, modo="lista", nomes=nomes)
    slug = r.get("campanha")
    fontes = ((r.get("campanhas") or {}).get(slug) or {}).get("fontes") or {}
    if fontes.get("modo") == "lista":
        print(f"Campanha {slug!r} pesquisa em: {', '.join(fontes.get('nomes') or [])}")
    else:
        print(f"Campanha {slug!r} pesquisa em TODAS as fontes ativas do cadastro.")
    print("O cadastro de fontes segue global: `sources add` vale para todas as campanhas.")


def cmd_campanha_entrega(a):
    """Lista e remetente da campanha. Campo vazio LIMPA e volta a herdar o global."""
    campos = {k: v for k, v in (("list_key", a.list_key), ("list_name", a.list_name),
                                ("from_email", a.from_email), ("from_name", a.from_name))
              if v is not None}
    if not campos:
        sys.exit("Informe ao menos um de: --list-key, --list-name, --from-email, --from-name.")
    r = bc.set_campanha("entrega", campanha=a.campanha, **campos)
    slug = r.get("campanha")
    print(f"Entrega da campanha {slug!r} atualizada.\n")
    _render_entrega(bc.get_campanha_status(slug).get("entrega") or {})


def _render_entrega(e):
    origem = e.get("origem") or {}
    for campo, rotulo in (("list_key", "Lista (key) "), ("list_name", "Lista (nome)"),
                          ("from_email", "Remetente   "), ("from_name", "Nome exibido")):
        valor = e.get(campo) or "—"
        print(f"  {rotulo}: {valor}  [{origem.get(campo, 'ausente')}]")
    print("  precedência: edição > campanha > settings (global) > config do container")


def cmd_campanha_formato(a):
    r = bc.set_campanha("formato", campanha=a.campanha, formato=a.formato or "")
    slug = r.get("campanha")
    escolhido = ((r.get("campanhas") or {}).get(slug) or {}).get("formato") or "daily-drops"
    print(f"Campanha {slug!r} passa a escrever no formato {escolhido!r}.")
    print("Formato é par prompt+template versionado: criar um novo é PR de dev.")


def cmd_campanha_ativar(a):
    r = bc.set_campanha("ativar", campanha=a.campanha)
    print(f"Campanha {r.get('campanha')!r} ATIVA: volta ao tick e aceita edição nova.")


def cmd_campanha_desativar(a):
    r = bc.set_campanha("desativar", campanha=a.campanha)
    print(f"Campanha {r.get('campanha')!r} desativada: sai do tick e recusa edição nova.")
    print("Memória e histórico ficam. Para voltar: campanha ativar --campanha "
          f"{r.get('campanha')}")


def cmd_campanha_agenda(a):
    """Frente fina do grupo `schedule`, para a agenda caber na mesma tela do resto.

    Um comando só porque o passo real do operador é um só: 'esta campanha sai 09:00 nos dias
    úteis, ligada'. Em três comandos, esquecer o terceiro deixa a agenda gravada e desligada,
    que é indistinguível de não ter feito nada."""
    cfg = {}
    if a.time is not None:
        cfg["send_time"] = a.time
    if a.days is not None:
        cfg["weekdays"] = _parse_days(a.days)
    if a.until is not None:
        cfg["until"] = a.until or None
    if a.on:
        cfg["enabled"] = True
    if a.off:
        cfg["enabled"] = False
    if a.on and a.off:
        sys.exit("Use --on OU --off, não os dois.")
    if not cfg:
        _render_schedule(bc.get_schedule(a.campanha))
        return
    _render_schedule(bc.set_schedule(_cfg_campanha(a, cfg)))


def cmd_campanha_status(a):
    """O raio-X: os cinco eixos de config juntos, mais agenda, memória e edições.

    Cinco eixos por campanha só são operáveis se existir uma tela que mostre os cinco lado a
    lado. Sem ela, 'por que esta edição saiu assim?' vira uma caça a cinco documentos."""
    r = bc.get_campanha_status(a.campanha)
    marca = " ★ padrão" if r.get("padrao") else ""
    estado = "ativa" if r.get("ativa") else "DESATIVADA"
    titulo = f"Campanha {r['campanha']} — {r.get('nome') or r['campanha']}"
    print(f"{titulo}{marca}   [{estado}]\n" + "━" * max(len(titulo) + 12, 48))

    regra = r.get("regra") or {}
    print(f"Curadoria : janela {_fmt_janela(regra.get('janela_dias'))} · "
          f"título {regra.get('titulo_modo')} · "
          f"{regra.get('bloqueados', 0)} bloqueio(s) · {regra.get('liberados', 0)} liberação(ões)")

    f = r.get("fontes") or {}
    if f.get("modo") == "lista":
        print(f"Fontes    : {len(f.get('entram') or [])} de "
              f"{len(f.get('selecionadas') or [])} selecionada(s) — "
              f"{', '.join(f.get('entram') or []) or 'nenhuma'}")
    else:
        print(f"Fontes    : todas as ativas do cadastro ({len(f.get('entram') or [])})")
    for aviso in (f.get("avisos") or []):
        print(f"            ⚠ {aviso}")

    fmt = r.get("formato") or {}
    print(f"Formato   : {fmt.get('nome')} — {fmt.get('prompt_write')} + {fmt.get('template')}")
    temas = r.get("temas") or []
    print(f"Temas     : {', '.join(t.get('slug', '') for t in temas) if temas else 'nenhum'}")
    if temas:
        v = r.get("variedade") or {}
        print(f"Variedade : até {v.get('max_por_edicao')} por tema na edição · "
              f"-{v.get('penalidade')} se saiu em {v.get('limite_aparicoes')}+ das últimas "
              f"{v.get('janela_edicoes')}")
    regras = r.get("regras") or []
    resumo = ", ".join(f"{x.get('id')} {x.get('pontos'):+d}" for x in regras)
    print(f"Regras    : {len(regras)} do operador ({resumo})" if regras
          else "Regras    : só as de fábrica do score.md")
    fe = r.get("fechamento") or {}
    print(f"Fechamento: {'ligado' if fe.get('ligado') else 'desligado'}"
          + (f" · {fe.get('catalogo_url')}" if fe.get("catalogo_url") else ""))
    if r.get("perfil"):
        print(f"Perfil    : {', '.join(f'{k}={v}' for k, v in sorted(r['perfil'].items()))}")

    print("Entrega   :")
    _render_entrega(r.get("entrega") or {})

    ag = r.get("agenda") or {}
    if ag.get("erro"):
        print(f"Agenda    : ⚠ não consegui ler ({ag['erro']})")
    else:
        dias = ",".join(_DAYNAMES[d] for d in (ag.get("weekdays") or []) if 0 <= d <= 6)
        estado_ag = "ligada" if ag.get("enabled") else "desligada"
        envio = "auto-send" if ag.get("auto_send") else "revisão manual"
        print(f"Agenda    : {ag.get('send_time') or '--:--'} · {dias or 'sem dias'} · "
              f"{estado_ag} · {envio}")
        if ag.get("last_run_date"):
            print(f"            última rodada: {ag['last_run_date']}")

    mem = r.get("memoria") or {}
    eds = r.get("edicoes") or {}
    print(f"Memória   : {mem.get('links', 0)} link(s) de {mem.get('edicoes', 0)} edição(ões)")
    print(f"Edições   : {eds.get('total', 0)} no total · "
          f"R$ {eds.get('custo_brl_ultimas', 0):.2f} nas últimas {len(eds.get('ultimas') or [])}")
    for e in (eds.get("ultimas") or []):
        print(f"            {STAGE_GLYPH.get(e['stage'], e['stage'])} {e['edition']:28} "
              f"{e.get('subject', '')[:44]}")
    print(f"\nPróxima edição desta campanha: {r.get('edicao_referencia')}")


# ------------------------------------------- temas e variedade (PROD-4409, v1.9.0)
# Toda mudança aqui segue a regra das outras configs da campanha: mostra como está, diz o
# que vai mudar e só grava com "s". `--sim` pula a pergunta, para quem roda em lote.
def _confirma_mudanca(a, pergunta):
    if getattr(a, "sim", False):
        return True
    if not _confirma(f"\n{pergunta} [s/N] "):
        print("Nada mudou.")
        return False
    return True


def _render_temas(temas):
    if not temas:
        print("  (nenhum tema: a campanha roda sem etiqueta, penalidade nem teto por tema)")
        return
    for t in temas:
        print(f"  {t.get('slug'):24} {t.get('descricao') or ''}")


def _render_variedade(v):
    print(f"  no máximo {v.get('max_por_edicao')} nota(s) do mesmo tema por edição")
    print(f"  tema que saiu em {v.get('limite_aparicoes')} ou mais das últimas "
          f"{v.get('janela_edicoes')} edições perde {v.get('penalidade')} ponto(s)")


def _render_relatorio_temas(r):
    limite = r.get("limite_pct", 30)
    print(f"Temas por semana — campanha {r.get('campanha')}  (meta: nenhum tema acima de "
          f"{limite}% das notas)\n" + "━" * 60)
    for s_ in (r.get("semanas") or []):
        print(f"\n{s_['inicio']} a {s_['fim']} · {s_.get('notas', 0)} nota(s) em "
              f"{s_.get('edicoes', 0)} edição(ões)")
        if not s_.get("notas"):
            print("  sem edição enviada")
            continue
        for tema, v in (s_.get("temas") or {}).items():
            marca = "  ⚠ acima de " + f"{limite}%" if tema in (s_.get("acima_do_limite") or []) \
                else ""
            print(f"  {tema:24} {v['notas']:3}  {v['pct']:5.1f}%{marca}")
    print("\n'sem tema' é nota de antes dos temas ou que o modelo não classificou.")


def cmd_campanha_temas(a):
    """Lista, acrescenta ou remove temas da campanha, ou mostra o relatório por semana."""
    if a.relatorio:
        _render_relatorio_temas(bc.get_temas(a.campanha, a.semanas))
        return
    if a.add and a.remover:
        sys.exit("Use --add OU --remover, não os dois.")
    st = bc.get_campanha_status(a.campanha)
    slug = st.get("campanha") or a.campanha or CAMPANHA_PADRAO
    print(f"Temas da campanha {slug}:")
    _render_temas(st.get("temas") or [])
    if not a.add and not a.remover:
        return
    if a.add:
        if not (a.descricao or "").strip():
            sys.exit("Tema novo precisa de --descricao: é ela que o modelo lê para escolher.")
        existe = any(t.get("slug") == a.add for t in (st.get("temas") or []))
        verbo = "Trocar a descrição de" if existe else "Acrescentar"
        if not _confirma_mudanca(a, f"{verbo} {a.add!r} ({a.descricao.strip()})?"):
            return
        bc.set_campanha("temas", campanha=a.campanha, acao="add", slug=a.add,
                        descricao=a.descricao)
    else:
        if not _confirma_mudanca(a, f"Remover {a.remover!r}? Notas já enviadas mantêm o tema."):
            return
        bc.set_campanha("temas", campanha=a.campanha, acao="remover", slug=a.remover)
    print("\nGravado. Vale a partir da próxima edição gerada:")
    _render_temas(bc.get_campanha_status(a.campanha).get("temas") or [])


def cmd_campanha_variedade(a):
    """Teto de notas do mesmo tema por edição e penalidade de tema repetido."""
    campos = {k: v for k, v in (("max_por_edicao", a.max_por_edicao),
                                ("janela_edicoes", a.janela),
                                ("limite_aparicoes", a.limite),
                                ("penalidade", a.penalidade)) if v is not None}
    st = bc.get_campanha_status(a.campanha)
    print(f"Variedade da campanha {st.get('campanha') or a.campanha or CAMPANHA_PADRAO}:")
    _render_variedade(st.get("variedade") or {})
    if not st.get("temas"):
        print("  (sem temas na campanha, estes números não se aplicam: veja `campanha temas`)")
    if not campos:
        return
    novo = {**(st.get("variedade") or {}), **campos}
    print("\nPassa a ser:")
    _render_variedade(novo)
    if not _confirma_mudanca(a, "Gravar?"):
        return
    bc.set_campanha("variedade", campanha=a.campanha, **campos)
    print("\nGravado. Vale a partir da próxima edição gerada.")


def _render_regras(regras):
    if not regras:
        print("  (nenhuma: valem só as regras de fábrica do score.md)")
        return
    for r in regras:
        quem = f"  — {r.get('por')}, {str(r.get('em') or '')[:10]}" if r.get("por") else ""
        print(f"  [{r.get('id')}] {r.get('pontos'):+d}  {r.get('texto')}{quem}")


def cmd_campanha_regras(a):
    """Bônus e penalidades do operador, que entram no prompt de pontuação da campanha."""
    acoes = [x for x in (a.add, a.editar, a.remover) if x]
    if len(acoes) > 1:
        sys.exit("Use uma ação por vez: --add, --editar ou --remover.")
    st = bc.get_campanha_status(a.campanha)
    print(f"Regras de pontuação da campanha {st.get('campanha') or a.campanha or CAMPANHA_PADRAO}:")
    _render_regras(st.get("regras") or [])
    if not acoes:
        return
    if a.add:
        if a.pontos is None:
            sys.exit("Regra nova precisa de --pontos (ex.: 10 ou -15).")
        if not _confirma_mudanca(a, f"Acrescentar ({a.pontos:+d}) \"{a.add}\"?"):
            return
        bc.set_campanha("regras", campanha=a.campanha, acao="add", texto=a.add, pontos=a.pontos)
    elif a.editar:
        if a.texto is None and a.pontos is None:
            sys.exit("Informe --texto, --pontos ou os dois.")
        partes = [f"pontos {a.pontos:+d}" if a.pontos is not None else "",
                  f"texto \"{a.texto}\"" if a.texto is not None else ""]
        if not _confirma_mudanca(a, f"Mudar {a.editar}: {', '.join(p for p in partes if p)}?"):
            return
        bc.set_campanha("regras", campanha=a.campanha, acao="editar", id=a.editar,
                        texto=a.texto, pontos=a.pontos)
    else:
        if not _confirma_mudanca(a, f"Remover {a.remover}?"):
            return
        bc.set_campanha("regras", campanha=a.campanha, acao="remover", id=a.remover)
    print("\nGravado. Vale a partir da próxima edição gerada:")
    _render_regras(bc.get_campanha_status(a.campanha).get("regras") or [])


def _render_fechamento(f):
    estado = "LIGADO" if f.get("ligado") else "desligado"
    print(f"  {estado} · título \"{f.get('titulo')}\"")
    print(f"  catálogo: {f.get('catalogo_url') or '(nenhum)'}")
    print(f"  UTM: {f.get('utm')}   ({{data}} vira a data da edição)")


def _baixa_json(url):
    import json, urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "woow-news-cli"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read(2_000_001).decode("utf-8"))


def _confere_catalogo(url, temas_campanha):
    """Mesmo contrato que o broker aplica (orchestrator._valida_catalogo), para o time que
    publica o JSON ver o que fica de fora ANTES de ligar o bloco."""
    try:
        doc = _baixa_json(url)
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ não consegui ler o catálogo: {exc}")
        return
    lista = doc.get("itens") if isinstance(doc, dict) else doc
    if not isinstance(lista, list):
        print("  ✗ o JSON não tem lista de itens (esperado {\"itens\": [...]} ou [...])")
        return
    ok, fora, temas_desconhecidos = 0, [], Counter()
    for n, c in enumerate(lista, 1):
        problemas = []
        if not isinstance(c, dict):
            fora.append((n, "não é objeto")); continue
        if not (isinstance(c.get("titulo"), str) and c["titulo"].strip()):
            problemas.append("sem titulo")
        if not (isinstance(c.get("url"), str) and c["url"].startswith("https://")):
            problemas.append("url precisa ser https://")
        if c.get("tipo") not in ("artigo", "mkase"):
            problemas.append("tipo precisa ser artigo ou mkase")
        if not isinstance(c.get("temas"), list) \
                or not all(isinstance(t, str) for t in c["temas"]):
            problemas.append("temas precisa ser lista de textos")
        if problemas:
            fora.append((n, ", ".join(problemas))); continue
        ok += 1
        # Mesma normalização do broker (orchestrator._valida_catalogo).
        for t in (t.strip().lower() for t in c["temas"] if t.strip()):
            if t not in temas_campanha:
                temas_desconhecidos[t] += 1
    print(f"  {ok} item(ns) válido(s), {len(fora)} fora do contrato")
    for n, motivo in fora[:10]:
        print(f"    item {n}: {motivo}")
    if temas_desconhecidos:
        print("  temas que não estão na lista da campanha (o item nunca vai casar por eles):")
        for t, q in temas_desconhecidos.most_common():
            print(f"    {t} ({q} item(ns))")


def _sobe_catalogo(a):
    """Publica o catálogo do bloco a partir de um arquivo local (PROD-4453). Quem opera não tem
    acesso ao bucket: o broker confere o arquivo e grava. Publicar não liga o bloco."""
    if a.catalogo or a.titulo or a.utm or a.ligar or a.desligar or a.conferir:
        sys.exit("--subir-catalogo vai sozinho. Depois de subir, ligue com: "
                 "campanha fechamento --ligar")
    caminho = Path(a.subir_catalogo).expanduser()
    try:
        catalogo = json.loads(caminho.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sys.exit(f"Não achei o arquivo {caminho}.")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        sys.exit(f"Não consegui ler {caminho} como JSON: {e}")
    lista = catalogo.get("itens") if isinstance(catalogo, dict) else catalogo
    n = len(lista) if isinstance(lista, list) else 0
    print(f"Catálogo {caminho.name}: {n} item(ns). O broker confere cada um antes de publicar;")
    print("se algum estiver fora do formato, nada é publicado e ele diz qual.")
    if not _confirma_mudanca(a, "Publicar?"):
        return
    r = bc.subir_catalogo(catalogo, campanha=a.campanha)
    print(f"\nPublicado: {r.get('itens')} item(ns) em {r.get('url')}")
    print(f"A campanha {r.get('campanha')} passou a usar este catálogo.")
    if r.get("temas_fora_da_campanha"):
        print("Temas do catálogo que a campanha não tem (esses links nunca saem): "
              + ", ".join(r["temas_fora_da_campanha"]))
    if r.get("temas_sem_link"):
        print("Temas da campanha sem link no catálogo: " + ", ".join(r["temas_sem_link"]))
    if not r.get("ligado"):
        print("\nO bloco continua desligado. Para ligar: campanha fechamento --ligar")


def cmd_campanha_fechamento(a):
    """Bloco "Leia também na mK": liga, desliga, aponta o catálogo, título e UTM."""
    if a.ligar and a.desligar:
        sys.exit("Use --ligar OU --desligar, não os dois.")
    if getattr(a, "subir_catalogo", None):
        return _sobe_catalogo(a)
    st = bc.get_campanha_status(a.campanha)
    f = st.get("fechamento") or {}
    print(f"Bloco de fechamento da campanha {st.get('campanha') or a.campanha or CAMPANHA_PADRAO}:")
    _render_fechamento(f)
    if a.conferir:
        url = a.catalogo or f.get("catalogo_url")
        if not url:
            sys.exit("Sem catálogo para conferir: passe --catalogo URL.")
        print(f"\nConferindo {url}")
        _confere_catalogo(url, {t.get("slug") for t in (st.get("temas") or [])})
        return
    campos = {}
    if a.ligar:
        campos["ligado"] = True
    if a.desligar:
        campos["ligado"] = False
    for chave, valor in (("catalogo_url", a.catalogo), ("titulo", a.titulo), ("utm", a.utm)):
        if valor is not None:
            campos[chave] = valor
    if not campos:
        return
    print("\nPassa a ser:")
    _render_fechamento({**f, **campos})
    if not _confirma_mudanca(a, "Gravar?"):
        return
    bc.set_campanha("fechamento", campanha=a.campanha, **campos)
    print("\nGravado. Vale a partir da próxima edição gerada.")


def monta_parser():
    """Fora do main() para o teste conseguir perguntar qual função cada subcomando chama.
    Com a árvore montada dentro do main(), a única forma de checar a fiação era rodar o
    comando de verdade."""
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("queue").set_defaults(fn=cmd_queue)
    met = sub.add_parser("metrics")
    met.add_argument("--campanha", default=None, help="só as edições desta campanha")
    met.set_defaults(fn=cmd_metrics)
    sub.add_parser("sync").set_defaults(fn=cmd_sync)
    r = sub.add_parser("run"); r.add_argument("--edition", required=True); r.add_argument("--stage")
    r.set_defaults(fn=cmd_run)
    ap = sub.add_parser("add-pauta")
    ap.add_argument("--edition", required=True); ap.add_argument("--title", required=True)
    ap.add_argument("--content", default=""); ap.add_argument("--link", default="")
    ap.set_defaults(fn=cmd_add_pauta)
    sub.add_parser("list-lists").set_defaults(fn=cmd_list_lists)
    cl = sub.add_parser("create-list")
    cl.add_argument("--name", required=True)
    cl.add_argument("--emails", default=None, help="CSV de emails")
    cl.add_argument("--emails-file", default=None, help="arquivo (1 por linha ou CSV)")
    cl.add_argument("--description", default=None)
    cl.set_defaults(fn=cmd_create_list)
    sl = sub.add_parser("set-list")
    sl.add_argument("--list-key", default=None); sl.add_argument("--name", default=None)
    sl.set_defaults(fn=cmd_set_list)
    cc = sub.add_parser("create-campaign")
    cc.add_argument("--edition", required=True)
    cc.add_argument("--type", choices=["news_auto", "manual_html"], default="news_auto")
    cc.add_argument("--html", default=None, help="arquivo HTML pronto (manual_html)")
    cc.add_argument("--subject", default=None, help="assunto do email (manual_html)")
    cc.add_argument("--preheader", default=None, help="preheader/preview text (manual_html)")
    cc.add_argument("--list-key", default=None, help="lista ZMA por campanha (override do alvo global)")
    cc.add_argument("--campanha", default=None,
                    help="campanha recorrente cuja regra de curadoria a edição herda "
                         "(omitido: a padrão). Crie antes com 'curadoria criar'.")
    cc.set_defaults(fn=cmd_create_campaign)
    sub.add_parser("list-senders").set_defaults(fn=cmd_list_senders)
    ss = sub.add_parser("set-sender")
    ss.add_argument("--from-email", required=True)
    ss.add_argument("--from-name", default=None)
    ss.set_defaults(fn=cmd_set_sender)
    sh = sub.add_parser("set-html")
    sh.add_argument("--edition", required=True)
    sh.add_argument("--html", required=True, help="arquivo HTML que substitui o preview da edição")
    sh.set_defaults(fn=cmd_set_html)

    ah = sub.add_parser("auditar-html", help="confere as imagens de um HTML antes de importar no Zoho")
    ah.add_argument("--html", required=True, help="arquivo HTML a conferir")
    ah.set_defaults(fn=cmd_auditar_html)
    sub.add_parser("versions").set_defaults(fn=cmd_versions)
    rel = sub.add_parser("release")
    rel.add_argument("--notes", required=True, help="uma linha sobre o que mudou nesta versão")
    rel.set_defaults(fn=cmd_release)
    src = sub.add_parser("sources")
    srcsub = src.add_subparsers(dest="sources_cmd", required=True)
    sls = srcsub.add_parser("list")
    sls.add_argument("--campanha", default=None,
                     help="de qual campanha contar publicadas/barradas (omitido: a padrão)")
    sls.set_defaults(fn=cmd_sources_list)
    stt = srcsub.add_parser("test")
    stt.add_argument("--name", default=None, help="testa só essa fonte (mesmo desativada)")
    stt.set_defaults(fn=cmd_sources_test)
    sad = srcsub.add_parser("add")
    sad.add_argument("--name", required=True, help="nome da fonte, ex: \"Retail Dive\"")
    sad.add_argument("--url", required=True, help="URL do feed RSS/Atom")
    sad.add_argument("--note", default=None)
    sad.set_defaults(fn=cmd_sources_add)
    sul = srcsub.add_parser("set-url")
    sul.add_argument("--name", required=True); sul.add_argument("--url", required=True)
    sul.set_defaults(fn=cmd_sources_set_url)
    for _op, _fn in (("enable", cmd_sources_enable), ("disable", cmd_sources_disable),
                     ("remove", cmd_sources_remove)):
        _p = srcsub.add_parser(_op)
        _p.add_argument("--name", required=True)
        _p.set_defaults(fn=_fn)
    # `--campanha` é sempre opcional (menos em criar/remover, que nomeiam a campanha): sem
    # ele o broker resolve a padrão. Exigir o slug todo dia só faria o operador digitar
    # "daily-drops" em toda linha para não mudar nada.
    # ------------------------------------------------------------ grupo `campanha`
    _AJ_CAMP = "slug da campanha (omitido: a padrão)"
    cmp_ = sub.add_parser("campanha", help="a campanha e os cinco eixos de config dela")
    cmpsub = cmp_.add_subparsers(dest="campanha_cmd", required=True)
    cmpsub.add_parser("list").set_defaults(fn=cmd_curadoria_list)
    mcr = cmpsub.add_parser("criar")
    mcr.add_argument("--campanha", required=True, help="slug: minúsculas, números e hífen")
    mcr.add_argument("--nome", default=None, help="nome legível, ex: \"WooW! Beauty\"")
    mcr.add_argument("--copiar-de", default=None,
                     help="copia a regra de outra campanha (sem bloqueios nem liberações)")
    mcr.set_defaults(fn=cmd_curadoria_criar)
    mst = cmpsub.add_parser("status", help="o raio-X: config, agenda, memória e edições")
    mst.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mst.set_defaults(fn=cmd_campanha_status)
    mfo = cmpsub.add_parser("fontes", help="quais fontes esta campanha pesquisa")
    mfo.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mfo.add_argument("--usar", default=None, help="nomes separados por vírgula")
    mfo.add_argument("--todas", action="store_true", help="volta a pesquisar em tudo")
    mfo.set_defaults(fn=cmd_campanha_fontes)
    men = cmpsub.add_parser("entrega", help="lista e remetente desta campanha")
    men.add_argument("--campanha", default=None, help=_AJ_CAMP)
    men.add_argument("--list-key", default=None, help="vazio LIMPA e volta a herdar o global")
    men.add_argument("--list-name", default=None)
    men.add_argument("--from-email", default=None)
    men.add_argument("--from-name", default=None)
    men.set_defaults(fn=cmd_campanha_entrega)
    mfm = cmpsub.add_parser("formato", help="qual par prompt+template esta campanha usa")
    mfm.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mfm.add_argument("--formato", default=None, help="vazio volta ao formato de fábrica")
    mfm.set_defaults(fn=cmd_campanha_formato)
    mag = cmpsub.add_parser("agenda", help="horário, dias e liga/desliga, numa tacada")
    mag.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mag.add_argument("--time", default=None, help="HH:MM em BRT (ex.: 09:00)")
    mag.add_argument("--days", default=None, help="diario | util | seg,ter,qua,qui,sex")
    mag.add_argument("--until", default=None, help="YYYY-MM-DD (janela opcional; vazio limpa)")
    mag.add_argument("--on", action="store_true"); mag.add_argument("--off", action="store_true")
    mag.set_defaults(fn=cmd_campanha_agenda)
    for _op, _fn in (("ativar", cmd_campanha_ativar), ("desativar", cmd_campanha_desativar)):
        _p = cmpsub.add_parser(_op)
        _p.add_argument("--campanha", required=True)
        _p.set_defaults(fn=_fn)
    for _op, _fn in (("bloquear", cmd_curadoria_bloquear), ("liberar", cmd_curadoria_liberar)):
        _p = cmpsub.add_parser(_op)
        _p.add_argument("--link", required=True)
        _p.add_argument("--campanha", default=None, help=_AJ_CAMP)
        if _op == "bloquear":
            _p.add_argument("--motivo", default=None)
        _p.set_defaults(fn=_fn)
    mse = cmpsub.add_parser("set", help="janela e camada de título")
    mse.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mse.add_argument("--janela", type=int, default=None)
    mse.add_argument("--titulo", choices=["relatorio", "on", "off"], default=None)
    mse.set_defaults(fn=cmd_curadoria_set)
    mrm = cmpsub.add_parser("remover")
    mrm.add_argument("--campanha", required=True)
    mrm.set_defaults(fn=cmd_curadoria_remover)
    mte = cmpsub.add_parser("temas", help="lista de temas da campanha e relatório por semana")
    mte.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mte.add_argument("--add", default=None, metavar="SLUG",
                     help="acrescenta (ou redescreve) um tema, ex.: video-ia")
    mte.add_argument("--descricao", default=None, help="o que entra no tema (o modelo lê)")
    mte.add_argument("--remover", default=None, metavar="SLUG")
    mte.add_argument("--relatorio", action="store_true",
                     help="contagem de temas por semana, com percentual")
    mte.add_argument("--semanas", type=int, default=None, help="semanas no relatório (4)")
    mte.add_argument("--sim", action="store_true", help="grava sem perguntar")
    mte.set_defaults(fn=cmd_campanha_temas)
    mva = cmpsub.add_parser("variedade", help="teto por tema e penalidade de tema repetido")
    mva.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mva.add_argument("--max-por-edicao", type=int, default=None,
                     help="máximo de notas do mesmo tema numa edição (1 a 5)")
    mva.add_argument("--janela", type=int, default=None,
                     help="quantas edições anteriores olhar (0 desliga a penalidade)")
    mva.add_argument("--limite", type=int, default=None,
                     help="em quantas dessas edições o tema precisa ter saído para perder pontos")
    mva.add_argument("--penalidade", type=int, default=None, help="pontos a tirar (0 a 50)")
    mva.add_argument("--sim", action="store_true", help="grava sem perguntar")
    mva.set_defaults(fn=cmd_campanha_variedade)
    mrg = cmpsub.add_parser("regras", help="bônus e penalidades do operador na pontuação")
    mrg.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mrg.add_argument("--add", default=None, metavar="TEXTO",
                     help="a regra em linguagem natural, ex.: \"marca brasileira de moda\"")
    mrg.add_argument("--pontos", type=int, default=None, help="de -30 a 30, sem 0")
    mrg.add_argument("--editar", default=None, metavar="ID", help="ex.: r2")
    mrg.add_argument("--texto", default=None, help="texto novo (com --editar)")
    mrg.add_argument("--remover", default=None, metavar="ID")
    mrg.add_argument("--sim", action="store_true", help="grava sem perguntar")
    mrg.set_defaults(fn=cmd_campanha_regras)
    mfe = cmpsub.add_parser("fechamento", help="bloco \"Leia também na mK\" antes do CTA")
    mfe.add_argument("--campanha", default=None, help=_AJ_CAMP)
    mfe.add_argument("--ligar", action="store_true")
    mfe.add_argument("--desligar", action="store_true")
    mfe.add_argument("--catalogo", default=None, metavar="URL",
                     help="JSON público com os links (https)")
    mfe.add_argument("--titulo", default=None, help="título do bloco (até 60)")
    mfe.add_argument("--utm", default=None, help="parâmetros de UTM; {data} vira a data")
    mfe.add_argument("--conferir", action="store_true",
                     help="baixa o catálogo e mostra o que está fora do contrato")
    mfe.add_argument("--subir-catalogo", default=None, metavar="ARQUIVO",
                     help="publica o catálogo a partir de um JSON local")
    mfe.add_argument("--sim", action="store_true", help="grava sem perguntar")
    mfe.set_defaults(fn=cmd_campanha_fechamento)

    cur = sub.add_parser("curadoria")
    cursub = cur.add_subparsers(dest="curadoria_cmd", required=True)
    cursub.add_parser("list").set_defaults(fn=cmd_curadoria_list)
    ccr = cursub.add_parser("criar")
    ccr.add_argument("--campanha", required=True, help="slug: minúsculas, números e hífen")
    ccr.add_argument("--nome", default=None, help="nome legível, ex: \"WooW! Beauty\"")
    ccr.add_argument("--copiar-de", default=None,
                     help="copia a regra de outra campanha (sem bloqueios nem liberações)")
    ccr.set_defaults(fn=cmd_curadoria_criar)
    cse = cursub.add_parser("set")
    cse.add_argument("--campanha", default=None)
    cse.add_argument("--janela", type=int, default=None,
                     help="dias que a matéria fica fora da pauta; 0 desliga a trava")
    cse.add_argument("--titulo", choices=["relatorio", "on", "off"], default=None,
                     help="camada de similaridade de título")
    cse.set_defaults(fn=cmd_curadoria_set)
    cst = cursub.add_parser("status")
    cst.add_argument("--campanha", default=None)
    cst.set_defaults(fn=cmd_curadoria_status)
    chi = cursub.add_parser("historico")
    chi.add_argument("--campanha", default=None)
    chi.add_argument("--dias", type=int, default=None, help="recorte do histórico")
    chi.set_defaults(fn=cmd_curadoria_historico)
    cbl = cursub.add_parser("bloquear")
    cbl.add_argument("--link", required=True); cbl.add_argument("--campanha", default=None)
    cbl.add_argument("--motivo", default=None)
    cbl.set_defaults(fn=cmd_curadoria_bloquear)
    clb = cursub.add_parser("liberar")
    clb.add_argument("--link", required=True); clb.add_argument("--campanha", default=None)
    clb.set_defaults(fn=cmd_curadoria_liberar)
    crm = cursub.add_parser("remover")
    crm.add_argument("--campanha", required=True)
    crm.set_defaults(fn=cmd_curadoria_remover)
    cursub.add_parser("rebuild").set_defaults(fn=cmd_curadoria_rebuild)
    # Marca o grupo inteiro de uma vez, em vez de repetir a flag em doze parsers: acrescentar
    # um subcomando ao grupo antigo depois disto já nasce avisando.
    for _p in cursub.choices.values():
        _p.set_defaults(_grupo_antigo=True)
    # A agenda passou a ser POR CAMPANHA (`schedules/<campanha>.json`). `--campanha` é
    # opcional em todos, no padrão do grupo `sources`/`curadoria`: omitido, a padrão, e a
    # tela diz em qual campanha gravou.
    _AJUDA_CAMPANHA = "de qual campanha é a agenda (omitido: a padrão)"
    sch = sub.add_parser("schedule")
    ssub = sch.add_subparsers(dest="schedule_cmd", required=True)
    sst = ssub.add_parser("status")
    sst.add_argument("--campanha", default=None, help=_AJUDA_CAMPANHA)
    sst.set_defaults(fn=cmd_schedule_status)
    sset = ssub.add_parser("set")
    sset.add_argument("--time", default=None, help="HH:MM em BRT (ex.: 10:00)")
    sset.add_argument("--days", default=None, help="diario | util | seg,ter,qua,qui,sex,sab,dom")
    sset.add_argument("--until", default=None, help="YYYY-MM-DD (janela opcional; vazio limpa)")
    sset.add_argument("--campanha", default=None, help=_AJUDA_CAMPANHA)
    sset.set_defaults(fn=cmd_schedule_set)
    for _op, _fn in (("on", cmd_schedule_on), ("off", cmd_schedule_off)):
        _p = ssub.add_parser(_op)
        _p.add_argument("--campanha", default=None, help=_AJUDA_CAMPANHA)
        _p.set_defaults(fn=_fn)
    sas = ssub.add_parser("auto-send")
    sas.add_argument("mode", choices=["on", "off"])
    sas.add_argument("--campanha", default=None, help=_AJUDA_CAMPANHA)
    sas.set_defaults(fn=cmd_schedule_autosend)
    return p


def main():
    args = monta_parser().parse_args()
    _avisa_nome_novo(args)
    try:
        args.fn(args)
    except bc.BrokerError as e:
        # 403 de papel e 502 de validação viravam traceback, e a última linha mandava
        # refazer o login — remédio errado para "você não é admin" ou "URL inválida".
        sys.exit(f"\n{e}")
    except KeyboardInterrupt:
        sys.exit("\nCancelado.")


if __name__ == "__main__":
    main()
