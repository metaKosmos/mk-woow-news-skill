#!/usr/bin/env bash
# auditar-temas.sh — conta os temas das notas da WooW! Daily Drops por semana.
#
# Irmão do auditar-repeticao.sh: aquele confere se a mesma MATÉRIA voltou; este confere se o
# mesmo TEMA está dominando. Existe para medir a meta do pedido de 21/12/2026: nas 4 semanas
# seguintes, nenhum tema passa de 30% das notas.
#
# Lê o HTML do bucket PÚBLICO (mesmo bucket, mesmo caminho nl/<edição>.html), sem login e
# sem tocar no broker. Desde a v1.9.0 cada edição gerada com temas leva no <head> a marca
#   <meta name="woow:temas" content="agentic-commerce,video-ia,,provador-virtual">
# com o tema de cada nota, na ordem dos blocos ("" = nota sem tema). Edição sem a marca
# (anterior aos temas, ou com HTML trocado à mão pelo set-html) NÃO é contada como nota de
# tema nenhum: ela aparece à parte como "sem marca", para o zero não se passar por resultado.
#
# Uso:
#   bash broker/scripts/auditar-temas.sh 2026-12-22 2026-12-23
#   bash broker/scripts/auditar-temas.sh --todas --desde 2026-12-22
#   bash broker/scripts/auditar-temas.sh --campanha woow-beauty --todas
#   bash broker/scripts/auditar-temas.sh --todas --desde 2026-12-22 --limite 30
#
# Sai 0 só se toda edição foi lida e nenhum tema passou do limite em semana nenhuma. "sem
# tema" (nota que o modelo não classificou) é mostrado e nunca acusado: é ausência de dado.
#
# A mesma régua do `campanha temas --relatorio` do broker: semana de segunda a domingo, e o
# percentual é sobre as notas COM marca da semana. Os dois leem fontes diferentes (este o HTML
# público, aquele o índice de publicados), e é de propósito: se discordarem, um deles está
# quebrado, e é isso que a auditoria existe para mostrar.
set -uo pipefail

BUCKET="${PUBLIC_BUCKET:-mk-woow-news-public}"
# Base de download. Trocável para o teste apontar para arquivo local (file://).
BASE_URL="${WOOW_PUBLIC_BASE:-https://storage.googleapis.com/${BUCKET}}"
UA="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
CAMPANHA_PADRAO="daily-drops"

uso() {
  echo "uso: $0 [--campanha <slug>] [--limite 30] <edição> [edição...]" >&2
  echo "     $0 [--campanha <slug>] [--limite 30] --todas [--desde YYYY-MM-DD]" >&2
}

# Mesma régua de id do auditar-repeticao.sh (bash 3.2 do macOS: `case`, não regex).
_data_da_edicao() {
  case "$1" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) printf '%s' "$1" ;;
    *--[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) printf '%s' "${1##*--}" ;;
    *) printf '' ;;
  esac
}

_campanha_da_edicao() {
  case "$1" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) printf '%s' "$CAMPANHA_PADRAO" ;;
    *--[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]) printf '%s' "${1%--*}" ;;
    *) printf '' ;;
  esac
}

todas=0
desde=""
limite=30
campanha="$CAMPANHA_PADRAO"
edicoes_arg=()
while [ $# -gt 0 ]; do
  case "$1" in
    --todas) todas=1; shift ;;
    --campanha)
      [ $# -ge 2 ] || { echo "--campanha precisa de um slug" >&2; exit 2; }
      campanha="$2"; shift 2 ;;
    --desde)
      [ $# -ge 2 ] || { echo "--desde precisa de uma data (YYYY-MM-DD)" >&2; exit 2; }
      desde="$2"; shift 2 ;;
    --limite)
      [ $# -ge 2 ] || { echo "--limite precisa de um percentual inteiro" >&2; exit 2; }
      limite="$2"; shift 2 ;;
    -h|--help) uso; exit 0 ;;
    -*) echo "opção desconhecida: $1" >&2; uso; exit 2 ;;
    *) [ -n "$1" ] && edicoes_arg+=("$1"); shift ;;
  esac
done

if ! [[ "$limite" =~ ^[0-9]+$ ]] || [ "$limite" -lt 1 ] || [ "$limite" -gt 100 ]; then
  echo "--limite precisa ser inteiro de 1 a 100, veio: $limite" >&2; exit 2
fi
if [ -n "$desde" ] && ! [[ "$desde" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
  echo "--desde precisa estar em YYYY-MM-DD, veio: $desde" >&2; exit 2
fi
if ! [[ "$campanha" =~ ^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$ ]]; then
  echo "--campanha inválida: ${campanha}" >&2; exit 2
fi
if [ "$todas" -eq 1 ] && [ ${#edicoes_arg[@]} -gt 0 ]; then
  echo "--todas não combina com lista explícita de edições" >&2; exit 2
fi
if [ "$todas" -eq 0 ] && [ -n "$desde" ]; then
  echo "--desde só vale com --todas" >&2; exit 2
fi
if [ "$todas" -eq 0 ] && [ ${#edicoes_arg[@]} -eq 0 ]; then
  uso; exit 2
fi

ACUM="$(mktemp "${TMPDIR:-/tmp}/audtemas-acum.XXXXXX")" || { echo "não consegui criar temp" >&2; exit 1; }
LISTAGEM="$(mktemp "${TMPDIR:-/tmp}/audtemas-list.XXXXXX")" || { echo "não consegui criar temp" >&2; exit 1; }
PYREL="$(mktemp "${TMPDIR:-/tmp}/audtemas-rel.XXXXXX")" || { echo "não consegui criar temp" >&2; exit 1; }
trap 'rm -f "$ACUM" "$LISTAGEM" "$PYREL"' EXIT

edicoes=()
if [ "$todas" -eq 1 ]; then
  : > "$LISTAGEM"
  token=""
  while :; do
    u="https://storage.googleapis.com/storage/v1/b/${BUCKET}/o?prefix=nl/&fields=items(name)%2CnextPageToken&maxResults=500"
    [ -n "$token" ] && u="${u}&pageToken=${token}"
    resp="$(curl -fsS --max-time 30 "$u")" || { echo "não consegui listar o bucket ${BUCKET}" >&2; exit 1; }
    printf '%s\n' "$resp" >> "$LISTAGEM"
    token="$(printf '%s' "$resp" | grep -o '"nextPageToken": *"[^"]*"' | sed -E 's/.*"([^"]*)"$/\1/')"
    [ -n "$token" ] || break
  done
  if [ "$campanha" = "$CAMPANHA_PADRAO" ]; then
    padrao_nome='"name": *"nl/[0-9]\{4\}-[0-9]\{2\}-[0-9]\{2\}\.html"'
    padrao_sed='s#.*"nl/([0-9]{4}-[0-9]{2}-[0-9]{2})\.html"#\1#'
  else
    padrao_nome="\"name\": *\"nl/${campanha}--[0-9]\{4\}-[0-9]\{2\}-[0-9]\{2\}\.html\""
    padrao_sed="s#.*\"nl/(${campanha}--[0-9]{4}-[0-9]{2}-[0-9]{2})\.html\"#\1#"
  fi
  while IFS= read -r ed; do
    [ -z "$ed" ] && continue
    if [ -n "$desde" ] && [[ "$(_data_da_edicao "$ed")" < "$desde" ]]; then
      continue
    fi
    edicoes+=("$ed")
  done < <(grep -o "$padrao_nome" "$LISTAGEM" | sed -E "$padrao_sed" | sort -u)
else
  for ed in "${edicoes_arg[@]}"; do
    dela="$(_campanha_da_edicao "$ed")"
    if [ -z "$dela" ]; then
      echo "edição sem data no id: ${ed} (esperado YYYY-MM-DD ou <slug>--YYYY-MM-DD)" >&2; exit 2
    fi
    if [ "$dela" != "$campanha" ]; then
      echo "edição de outra campanha na lista (--campanha ${campanha}): ${ed}" >&2; exit 2
    fi
    edicoes+=("$ed")
  done
fi

# Zero edição é erro, nunca "nenhum tema acima do limite": ver auditar-repeticao.sh.
if [ ${#edicoes[@]} -eq 0 ]; then
  echo "nenhuma edição da campanha ${campanha} para auditar. Nada foi verificado." >&2
  exit 1
fi

falhas=0
falhas_lista=()
: > "$ACUM"
for ed in "${edicoes[@]}"; do
  url="${BASE_URL}/nl/${ed}.html"
  if ! html_edicao="$(curl -fsS --max-time 30 -A "$UA" "$url")"; then
    echo "=== $ed === NÃO BAIXOU ($url)"
    falhas=$((falhas + 1)); falhas_lista+=("$ed"); continue
  fi
  # A marca tem forma fixa (o template a escreve), e o slug é [a-z0-9-]: grep basta.
  if marca="$(printf '%s' "$html_edicao" | grep -o '<meta name="woow:temas" content="[a-z0-9,-]*">' | head -n 1)" \
      && [ -n "$marca" ]; then
    temas="$(printf '%s' "$marca" | sed -E 's/.*content="([^"]*)".*/\1/')"
    printf '%s\t%s\t%s\n' "$ed" "$(_data_da_edicao "$ed")" "$temas" >> "$ACUM"
  else
    printf '%s\t%s\t%s\n' "$ed" "$(_data_da_edicao "$ed")" "__SEM_MARCA__" >> "$ACUM"
  fi
done

cat > "$PYREL" << 'PYEOF'
import sys
from datetime import date, timedelta

limite = int(sys.argv[2])
semanas = {}
for linha in open(sys.argv[1], encoding="utf-8"):
    ed, d, temas = linha.rstrip("\n").split("\t")
    dt = date.fromisoformat(d)
    ini = dt - timedelta(days=dt.weekday())
    s = semanas.setdefault(ini, {"notas": 0, "edicoes": 0, "sem_marca": [], "temas": {}})
    if temas == "__SEM_MARCA__":
        s["sem_marca"].append(ed)
        continue
    s["edicoes"] += 1
    for t in temas.split(","):
        t = t or "sem tema"
        s["notas"] += 1
        s["temas"][t] = s["temas"].get(t, 0) + 1

acima_total = 0
sem_marca_total = 0
for ini in sorted(semanas):
    s = semanas[ini]
    fim = ini + timedelta(days=6)
    print(f"\n{ini} a {fim} · {s['notas']} nota(s) em {s['edicoes']} edição(ões) com marca")
    for t, n in sorted(s["temas"].items(), key=lambda kv: (-kv[1], kv[0])):
        pct = 100.0 * n / s["notas"]
        acima = t != "sem tema" and pct > limite
        acima_total += acima
        print(f"  {t:24} {n:3}  {pct:5.1f}%" + (f"  ACIMA DE {limite}%" if acima else ""))
    if s["sem_marca"]:
        sem_marca_total += len(s["sem_marca"])
        print(f"  sem marca de tema (não contadas): {' '.join(s['sem_marca'])}")
print()
print(f"{acima_total} tema(s)-semana acima de {limite}%, "
      f"{sem_marca_total} edição(ões) sem marca de tema")
sys.exit(1 if acima_total else 0)
PYEOF

python3 -I "$PYREL" "$ACUM" "$limite"
rc_rel=$?

echo "${#edicoes[@]} edição(ões) pedida(s), $falhas não baixada(s)"
if [ "$falhas" -gt 0 ]; then
  echo "  não baixadas: ${falhas_lista[*]}"
fi
[ "$rc_rel" -eq 0 ] && [ "$falhas" -eq 0 ]
