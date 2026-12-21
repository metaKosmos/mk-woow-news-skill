"""broker/scripts/auditar-temas.sh — o instrumento da meta de 30% (PROD-4409).

Roda o script de verdade, com o bucket trocado por uma pasta local (file://). O controle
positivo vem primeiro: um instrumento que nunca acusa nada imita uma variedade que funciona.
"""
import pathlib
import shutil
import subprocess

import pytest

BROKER = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = BROKER / "scripts" / "auditar-temas.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("curl") is None,
                                reason="precisa de bash e curl")


def _bucket(tmp_path, edicoes):
    (tmp_path / "nl").mkdir()
    for ed, temas in edicoes.items():
        meta = "" if temas is None else f'<meta name="woow:temas" content="{temas}">'
        (tmp_path / "nl" / f"{ed}.html").write_text(
            f"<html><head>{meta}</head><body>x</body></html>", encoding="utf-8")
    return f"file://{tmp_path}"


def _roda(base, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                               "WOOW_PUBLIC_BASE": base}, timeout=60)


def test_exatamente_no_limite_nao_e_acusado(tmp_path):
    """A meta é "nenhum tema PASSA de 30%": 3 de 10 notas está no limite, não acima."""
    base = _bucket(tmp_path, {
        "2026-12-22": "agentic-commerce,agentic-commerce,video-ia,varejo-moda,",
        "2026-12-23": "agentic-commerce,provador-virtual,video-ia,midia-de-varejo,varejo-moda"})
    r = _roda(base, "2026-12-22", "2026-12-23")
    assert r.returncode == 0, r.stdout + r.stderr
    linha = next(l for l in r.stdout.splitlines() if l.strip().startswith("agentic-commerce"))
    assert linha.split()[1:] == ["3", "30.0%"]


def test_controle_positivo_acusa_de_fato(tmp_path):
    base = _bucket(tmp_path, {"2026-12-22": "agentic-commerce,agentic-commerce,video-ia"})
    r = _roda(base, "2026-12-22")
    assert r.returncode == 1
    assert "ACIMA DE 30%" in r.stdout


def test_semana_variada_sai_zero(tmp_path):
    base = _bucket(tmp_path, {
        "2026-12-22": "agentic-commerce,video-ia,varejo-moda,provador-virtual,midia-de-varejo",
        "2026-12-23": "agentic-commerce,video-ia,busca-ia,live-commerce,loja-fisica"})
    r = _roda(base, "2026-12-22", "2026-12-23")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "0 tema(s)-semana acima de 30%" in r.stdout


def test_sem_tema_nao_e_acusado(tmp_path):
    base = _bucket(tmp_path, {"2026-12-22": ",,,video-ia,agentic-commerce"})
    r = _roda(base, "2026-12-22")
    assert r.returncode == 0, r.stdout
    assert "sem tema" in r.stdout


def test_edicao_sem_marca_aparece_a_parte_e_nao_vira_nota(tmp_path):
    base = _bucket(tmp_path, {"2026-12-22": None,
                              "2026-12-23": "agentic-commerce,video-ia,varejo-moda,busca-ia"})
    r = _roda(base, "2026-12-22", "2026-12-23")
    assert "sem marca de tema (não contadas): 2026-12-22" in r.stdout
    assert "4 nota(s) em 1 edição(ões)" in r.stdout


def test_edicao_que_nao_baixa_reprova(tmp_path):
    base = _bucket(tmp_path, {"2026-12-22": "agentic-commerce,video-ia,varejo-moda,busca-ia"})
    r = _roda(base, "2026-12-22", "2026-12-24")
    assert r.returncode == 1
    assert "NÃO BAIXOU" in r.stdout


def test_edicao_de_outra_campanha_e_recusada(tmp_path):
    base = _bucket(tmp_path, {})
    r = _roda(base, "woow-beauty--2026-12-22")
    assert r.returncode == 2
