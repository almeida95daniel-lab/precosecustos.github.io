"""Robô da ANP: baixa o Levantamento de Preços de Combustíveis semanal.

Fluxo:
1. Lê a página "últimas semanas pesquisadas" e acha os links das planilhas
   resumo_semanal_lpc_AAAA-MM-DD_AAAA-MM-DD.xlsx e revendas_lpc_....xlsx.
   Se a página falhar, tenta adivinhar o endereço das últimas semanas.
2. Processa cada semana ainda não vista e acrescenta ao histórico.
3. Da semana mais recente, guarda também os postos mais baratos de cada cidade.

Uso:
  python robo/coletar_anp.py                       # coleta normal
  python robo/coletar_anp.py --resumo a.xlsx --revendas b.xlsx   # arquivos locais (teste)
"""
import argparse
import csv
import io
import re
import sys
from datetime import date, timedelta

import openpyxl

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
from comum import (CONFIG, DADOS, baixar, ler_json, normalizar, numero, produto_de,
                   salvar_json, titulo, uf_de)

# No começo de dez/2026 a página ".../precos/..." passou dias dando 404 enquanto uma cópia
# em ".../arquivos-precos/..." aparecia nas buscas. Tenta os dois (o que funcionou por último primeiro).
_RAIZ = "https://www.gov.br/anp/pt-br/assuntos/precos-e-defesa-da-concorrencia"
_NOME_PAGINA = "levantamento-de-precos-de-combustiveis-ultimas-semanas-pesquisadas"
PAGINAS = [f"{_RAIZ}/precos/{_NOME_PAGINA}", f"{_RAIZ}/arquivos-precos/{_NOME_PAGINA}"]
PAGINA = PAGINAS[0]
# Páginas "índice" onde procurar o link novo se todos os endereços acima mudarem de novo.
INDICES = [f"{_RAIZ}/precos", f"{_RAIZ}/arquivos-precos", _RAIZ]
BASES = [f"{_RAIZ}/precos/arquivos-lpc", f"{_RAIZ}/arquivos-precos/arquivos-lpc"]
BASE = BASES[0]
PASTA = DADOS / "anp"
# A ANP já usou "2026-10-04_2026-10-10" e "2026_10_11-2026_10_17": aceita qualquer separador.
RE_SEMANA = re.compile(r"(\d{4})[-_.](\d{1,2})[-_.](\d{1,2})[-_.](\d{4})[-_.](\d{1,2})[-_.](\d{1,2})\.xlsx", re.I)
CAMPOS_HIST = ["semana_fim", "nivel", "uf", "municipio", "produto", "postos", "medio", "minimo", "maximo"]


# ---------------------------------------------------------------- descoberta
def baixar_um(urls, **kw):
    """Tenta cada endereço candidato e devolve o primeiro que existir."""
    if isinstance(urls, str):
        urls = [urls]
    ultimo = None
    for u in urls:
        try:
            return baixar(u, **kw)
        except FileNotFoundError as e:
            ultimo = ultimo if isinstance(ultimo, RuntimeError) else e
        except RuntimeError as e:  # conexão recusada: ainda tenta os outros nomes
            ultimo = e
    raise ultimo or FileNotFoundError(urls)


def semana_do_nome(url):
    m = RE_SEMANA.search(url)
    if not m:
        return None
    a = date(int(m[1]), int(m[2]), int(m[3]))
    b = date(int(m[4]), int(m[5]), int(m[6]))
    return a, b


def baixar_pagina_lista():
    """Baixa a página com a lista das semanas. Tenta os endereços conhecidos e, se todos
    sumirem (404), procura o link novo nas páginas-índice da ANP."""
    erros = []
    for url in PAGINAS:
        try:
            html = baixar(url).decode("utf-8", "ignore")
            if "lpc_" in html:
                if url != PAGINAS[0]:
                    print(f"[ANP] lista lida no endereço de reserva {url}")
                return html
            erros.append(f"{url}: sem links de planilha")
        except Exception as e:
            erros.append(f"{url}: {type(e).__name__}")
    for indice in INDICES:
        try:
            html = baixar(indice, tentativas=1, timeout=30).decode("utf-8", "ignore")
        except Exception:
            continue
        for link in dict.fromkeys(re.findall(r'href\s*=\s*["\']([^"\']*%s[^"\'#?]*)' % _NOME_PAGINA, html)):
            if link.startswith("/"):
                link = "https://www.gov.br" + link
            if link in PAGINAS:
                continue
            try:
                pagina = baixar(link, tentativas=1).decode("utf-8", "ignore")
            except Exception:
                continue
            if "lpc_" in pagina:
                print(f"::warning::[ANP] a página da lista mudou de endereço para {link}; atualize PAGINAS em coletar_anp.py")
                return pagina
    raise RuntimeError("; ".join(erros))


def descobrir_semanas():
    """Devolve {(inicio, fim): {"resumo": url, "revendas": url}} das semanas publicadas."""
    semanas = {}
    try:
        html = baixar_pagina_lista()
        for tipo in ("resumo_semanal_lpc", "revendas_lpc"):
            padrao = re.compile(r"""(?:href\s*=\s*["'])?((?:https?:)?//?[^\s"'<>]*%s_[^\s"'<>]+?\.xlsx)""" % tipo, re.I)
            for url in padrao.findall(html):
                if url.startswith("//"):
                    url = "https:" + url
                elif url.startswith("/"):
                    url = "https://www.gov.br" + url
                s = semana_do_nome(url)
                if s:
                    semanas.setdefault(s, {})["resumo" if tipo.startswith("resumo") else "revendas"] = url
    except Exception as e:
        print(f"::warning::[ANP] página de listagem indisponível ({e}); vou tentar adivinhar os endereços.")

    # A semana da ANP vai de domingo a sábado. Além dos links da página (que às vezes
    # demora a ser atualizada), testa o endereço padrão das semanas mais recentes.
    achadas = [s for s, v in semanas.items() if "resumo" in v]
    mais_nova = max((s[1] for s in achadas), default=date(2000, 1, 1))
    if not achadas:  # página fora do ar: não adivinha semanas que já temos
        try:
            mais_nova = max(mais_nova, date.fromisoformat(ler_json(PASTA / "ultima.json", {}).get("semana_fim", "")))
        except ValueError:
            pass
    hoje = date.today()
    sabado = hoje - timedelta(days=(hoje.weekday() - 5) % 7)
    for k in range(0, 16 if not achadas else 8):
        fim = sabado - timedelta(weeks=k)
        ini = fim - timedelta(days=6)
        if fim <= mais_nova or (ini, fim) in semanas:
            continue
        nomes = [f"{ini:%Y_%m_%d}-{fim:%Y_%m_%d}.xlsx", f"{ini:%Y-%m-%d}_{fim:%Y-%m-%d}.xlsx"]
        if k < 2:  # semanas mais novas: a ANP às vezes troca o separador; testa variações
            nomes += [f"{ini:%Y-%m-%d}-{fim:%Y-%m-%d}.xlsx", f"{ini:%Y_%m_%d}_{fim:%Y_%m_%d}.xlsx",
                      f"{ini:%Y_%m_%d}_{fim:%Y-%m-%d}.xlsx"]
        semanas[(ini, fim)] = {
            "resumo": [f"{b}/{fim.year}/resumo_semanal_lpc_{n}" for b in BASES for n in nomes],
            "revendas": [f"{b}/{fim.year}/revendas_lpc_{n}" for b in BASES for n in nomes],
            "adivinhado": True,
        }
    print(f"[ANP] semanas na página: {len(achadas)} (mais recente {mais_nova}); testando também {sum(1 for v in semanas.values() if v.get('adivinhado'))} endereços prováveis")
    return semanas


# ---------------------------------------------------------------- leitura das planilhas
def _linhas_com_cabecalho(ws, obrigatorios):
    """Acha a linha de cabeçalho (que contém todos os termos obrigatórios) e
    devolve dicionários {cabecalho_normalizado: valor} das linhas seguintes."""
    cab = None
    for linha in ws.iter_rows(values_only=True):
        if cab is None:
            norm = [normalizar(c) for c in linha]
            if all(any(t in c for c in norm) for t in obrigatorios):
                cab = norm
            continue
        if not any(v not in (None, "") for v in linha):
            continue
        yield dict(zip(cab, linha))
    if cab is None:
        raise ValueError(f"Cabeçalho não encontrado na aba {ws.title} (procurando {obrigatorios})")


def _col(reg, *termos, evitar=()):
    for chave, valor in reg.items():
        if chave and all(t in chave for t in termos) and not any(e in chave for e in evitar):
            return valor
    return None


def _aba(wb, nome):
    for ws in wb.worksheets:
        if normalizar(ws.title) == nome:
            return ws
    return None


def ler_resumo(conteudo: bytes):
    wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    registros = []
    for nivel, aba in (("municipio", "MUNICIPIOS"), ("estado", "ESTADOS"), ("brasil", "BRASIL")):
        ws = _aba(wb, aba)
        if ws is None:
            print(f"[ANP] aviso: aba {aba} não encontrada")
            continue
        for reg in _linhas_com_cabecalho(ws, ["PRODUTO", "PRECO MEDIO"]):
            prod = produto_de(_col(reg, "PRODUTO"))
            medio = numero(_col(reg, "PRECO MEDIO"))
            if not prod or medio is None:
                continue
            uf = municipio = ""
            if nivel in ("municipio", "estado"):
                uf = uf_de(_col(reg, "ESTADO") or _col(reg, "UF")) or ""
                if not uf:
                    continue
            if nivel == "municipio":
                municipio = titulo(_col(reg, "MUNICIPIO"))
                if not municipio:
                    continue
            registros.append({
                "nivel": nivel, "uf": uf, "municipio": municipio, "produto": prod,
                "postos": int(numero(_col(reg, "NUMERO DE POSTOS")) or 0),
                "medio": round(medio, 3),
                "minimo": numero(_col(reg, "PRECO MINIMO")),
                "maximo": numero(_col(reg, "PRECO MAXIMO")),
            })
    wb.close()
    return registros


def ler_revendas(conteudo: bytes, por_cidade=8):
    """Postos mais baratos por (UF, cidade, produto)."""
    wb = openpyxl.load_workbook(io.BytesIO(conteudo), read_only=True, data_only=True)
    ws = _aba(wb, "POSTOS REVENDEDORES") or wb.worksheets[0]
    grupos, todos = {}, {}
    for reg in _linhas_com_cabecalho(ws, ["CNPJ", "PRODUTO"]):
        prod = produto_de(_col(reg, "PRODUTO"))
        preco = numero(_col(reg, "PRECO DE REVENDA") or _col(reg, "PRECO"))
        uf = uf_de(_col(reg, "ESTADO") or _col(reg, "UF"))
        cidade = titulo(_col(reg, "MUNICIPIO"))
        if not (prod and preco and uf and cidade):
            continue
        nome = str(_col(reg, "FANTASIA") or "").strip() or str(_col(reg, "RAZAO") or "").strip()
        end = " ".join(str(x).strip() for x in (_col(reg, "ENDERECO"), _col(reg, "NUMERO", evitar=("POSTOS",))) if x not in (None, ""))
        coleta = _col(reg, "DATA DA COLETA")
        cnpj = re.sub(r"\D", "", str(_col(reg, "CNPJ") or ""))
        if cnpj:
            t = todos.setdefault(cnpj, {"nome": titulo(nome) or "Posto sem nome fantasia", "razao": titulo(str(_col(reg, "RAZAO") or "")),
                                        "bandeira": titulo(_col(reg, "BANDEIRA") or ""), "endereco": titulo(end),
                                        "bairro": titulo(_col(reg, "BAIRRO") or ""), "cep": str(_col(reg, "CEP") or "").strip(),
                                        "uf": uf, "cidade": cidade, "precos": {}})
            t["precos"][prod] = round(preco, 3)
            t["coleta"] = coleta.strftime("%d/%m") if hasattr(coleta, "strftime") else str(coleta or "")[:10]
        grupos.setdefault((uf, cidade, prod), []).append({
            "cnpj": cnpj,
            "nome": titulo(nome) or "Posto sem nome fantasia",
            "bandeira": titulo(_col(reg, "BANDEIRA") or ""),
            "endereco": titulo(end),
            "bairro": titulo(_col(reg, "BAIRRO") or ""),
            "preco": round(preco, 3),
            "coleta": coleta.strftime("%d/%m") if hasattr(coleta, "strftime") else str(coleta or "")[:10],
        })
    wb.close()
    saida = {}
    for (uf, cidade, prod), lista in grupos.items():
        lista.sort(key=lambda p: p["preco"])
        saida.setdefault(f"{uf}|{cidade}", {})[prod] = {"total": len(lista), "postos": lista[:por_cidade]}
    return saida, todos


SEMANAS_HIST_POSTO = 26


def registrar_postos(todos, fim):
    """Guarda todos os postos da semana e o histórico de preço de cada um (por CNPJ)."""
    atual = ler_json(PASTA / "revendas.json", {})
    if atual.get("semana_fim", "") <= fim.isoformat():
        salvar_json(PASTA / "revendas.json", {"semana_fim": fim.isoformat(), "postos": todos})
    hist = ler_json(PASTA / "revendas_hist.json", {})
    chave = fim.isoformat()
    for cnpj, t in todos.items():
        h = hist.setdefault(cnpj, {})
        for prod, preco in t["precos"].items():
            serie = [x for x in h.get(prod, []) if x[0] != chave] + [[chave, preco]]
            h[prod] = sorted(serie)[-SEMANAS_HIST_POSTO:]
    salvar_json(PASTA / "revendas_hist.json", hist)
    # cadastro de todos os postos já vistos: a ANP sorteia parte dos postos a cada semana,
    # então a página de um posto continua no ar (com a última coleta) quando ele fica de fora
    cad = ler_json(PASTA / "postos_cadastro.json", {})
    for cnpj, t in todos.items():
        if cad.get(cnpj, {}).get("visto", "") <= chave:
            cad[cnpj] = {k: v for k, v in t.items() if k != "precos"} | {"visto": chave}
    salvar_json(PASTA / "postos_cadastro.json", cad)


# ---------------------------------------------------------------- histórico
def carregar_historico():
    caminho = PASTA / "historico.csv"
    if not caminho.exists():
        return []
    with caminho.open(encoding="utf-8") as f:
        return list(csv.DictReader(f))


def gravar_historico(linhas):
    PASTA.mkdir(parents=True, exist_ok=True)
    linhas.sort(key=lambda r: (r["semana_fim"], r["nivel"], r["uf"], r["municipio"], r["produto"]))
    with (PASTA / "historico.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_HIST)
        w.writeheader()
        w.writerows(linhas)


def registrar_semana(historico, fim: date, registros):
    chave = fim.isoformat()
    historico[:] = [h for h in historico if h["semana_fim"] != chave]
    for r in registros:
        historico.append({"semana_fim": chave, **{k: ("" if r[k] is None else r[k]) for k in CAMPOS_HIST[1:]}})


# ---------------------------------------------------------------- nomes oficiais (IBGE)
def garantir_nomes_ibge():
    """A ANP publica nomes sem acento; o IBGE tem a grafia oficial."""
    destino = DADOS / "ibge_municipios.json"
    if destino.exists():
        return
    try:
        import json
        lista = json.loads(baixar("https://servicodados.ibge.gov.br/api/v1/localidades/municipios", tentativas=1, timeout=20))
        nomes = {}
        for m in lista:
            uf = None
            try:
                uf = m["microrregiao"]["mesorregiao"]["UF"]["sigla"]
            except (TypeError, KeyError):
                try:
                    uf = m["regiao-imediata"]["regiao-intermediaria"]["UF"]["sigla"]
                except (TypeError, KeyError):
                    pass
            if uf:
                nomes[f"{uf}|{normalizar(m['nome']).replace('-', ' ')}"] = m["nome"]
        salvar_json(destino, nomes)
        print(f"[IBGE] {len(nomes)} nomes de municípios salvos")
    except Exception as e:
        print(f"[IBGE] API do IBGE indisponível ({e}); tentando base aberta no GitHub")
        try:
            import csv as _csv
            ufs = {"11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO",
                   "21": "MA", "22": "PI", "23": "CE", "24": "RN", "25": "PB", "26": "PE", "27": "AL",
                   "28": "SE", "29": "BA", "31": "MG", "32": "ES", "33": "RJ", "35": "SP", "41": "PR",
                   "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF"}
            texto = baixar("https://raw.githubusercontent.com/kelvins/municipios-brasileiros/main/csv/municipios.csv").decode("utf-8")
            nomes = {}
            for m in _csv.DictReader(io.StringIO(texto)):
                uf = ufs.get(str(m.get("codigo_uf", "")).strip())
                if uf and m.get("nome"):
                    nomes[f"{uf}|{normalizar(m['nome']).replace('-', ' ')}"] = m["nome"]
            if nomes:
                salvar_json(destino, nomes)
                print(f"[IBGE] {len(nomes)} nomes de municípios salvos (base aberta)")
        except Exception as e2:
            print(f"[IBGE] nomes indisponíveis ({e2}); as cidades aparecerão como a ANP escreve")


def preencher_postos(semanas, quantas=6):
    """Primeira vez: baixa as planilhas de postos das últimas semanas para montar o histórico de cada posto."""
    reais = sorted([(k, v) for k, v in semanas.items() if v.get("revendas") and not v.get("adivinhado")], key=lambda kv: kv[0][1])
    if not reais:
        reais = sorted([(k, v) for k, v in semanas.items() if v.get("revendas")], key=lambda kv: kv[0][1])
    feitas = 0
    for (ini, fim), urls in reais[-(quantas + 2):]:
        try:
            bruto = baixar_um(urls["revendas"], timeout=180)
        except Exception:
            continue
        if not bruto.startswith(b"PK"):
            continue
        postos, todos = ler_revendas(bruto)
        if not todos:
            continue
        registrar_postos(todos, fim)
        feitas += 1
        print(f"[ANP] histórico de postos: semana {fim} ({len(todos)} postos)")
    if feitas:
        ultima = ler_json(PASTA / "ultima.json", {})
        print(f"[ANP] histórico de postos montado com {feitas} semanas (última: {ultima.get('semana_fim')})")


# ---------------------------------------------------------------- principal
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--resumo", help="planilha resumo_semanal local (teste)")
    ap.add_argument("--revendas", help="planilha revendas local (teste)")
    args = ap.parse_args()
    garantir_nomes_ibge()

    estado = ler_json(PASTA / "estado.json", {"semanas": []})
    historico = carregar_historico()
    vistas = set(estado["semanas"])

    if args.resumo:
        ini, fim = semana_do_nome(args.resumo)
        fila = [((ini, fim), {"resumo": args.resumo, "revendas": args.revendas, "local": True})]
    else:
        semanas = descobrir_semanas()
        ordem = sorted(semanas.items(), key=lambda kv: kv[0][1], reverse=True)
        limite = CONFIG.get("semanas_iniciais_anp", 12) if not vistas else 4
        adivinhadas = [kv for kv in ordem if kv[1].get("adivinhado")]
        reais = [kv for kv in ordem if not kv[1].get("adivinhado")]
        fila = [kv for kv in adivinhadas + reais[:limite] if kv[0][1].isoformat() not in vistas]
        fila.sort(key=lambda kv: kv[0][1], reverse=True)
        fila.reverse()  # mais antiga primeiro

    nova_ultima = None
    for (ini, fim), urls in fila:
        try:
            conteudo = open(urls["resumo"], "rb").read() if urls.get("local") else baixar_um(urls["resumo"])
        except FileNotFoundError:
            continue  # semana adivinhada que não existe
        except Exception as e:
            # semana adivinhada recente que não é 404: o portal pode estar recusando a conexão
            if not urls.get("adivinhado") or (date.today() - fim).days < 14:
                print(f"[ANP] erro na semana {fim}: {e}")
            continue
        if not conteudo.startswith(b"PK"):
            if not urls.get("adivinhado"):
                print(f"[ANP] semana {fim}: o endereço não devolveu uma planilha")
            continue
        registros = ler_resumo(conteudo)
        if not registros:
            print(f"[ANP] semana {fim}: planilha sem dados reconhecíveis")
            continue
        registrar_semana(historico, fim, registros)
        vistas.add(fim.isoformat())
        print(f"[ANP] semana {ini} a {fim}: {len(registros)} registros")
        if nova_ultima is None or fim > nova_ultima[1]:
            nova_ultima = (ini, fim, urls)

    if nova_ultima:
        ini, fim, urls = nova_ultima
        atual = ler_json(PASTA / "ultima.json", {})
        if not atual or atual.get("semana_fim", "") <= fim.isoformat():
            salvar_json(PASTA / "ultima.json", {"semana_inicio": ini.isoformat(), "semana_fim": fim.isoformat()})
            if urls.get("revendas"):
                try:
                    bruto = open(urls["revendas"], "rb").read() if urls.get("local") else baixar_um(urls["revendas"], timeout=180)
                    postos, todos = ler_revendas(bruto)
                    salvar_json(PASTA / "postos.json", {"semana_fim": fim.isoformat(), "cidades": postos})
                    registrar_postos(todos, fim)
                    print(f"[ANP] postos: {len(postos)} cidades")
                except Exception as e:
                    print(f"[ANP] planilha de postos indisponível ({e}); páginas sairão sem a lista de postos.")

    if not args.resumo and not (PASTA / "postos_cadastro.json").exists():
        preencher_postos(semanas)

    gravar_historico(historico)
    estado["semanas"] = sorted(vistas)
    salvar_json(PASTA / "estado.json", estado)
    print("[ANP] nada novo." if not fila else "[ANP] concluído.")


if __name__ == "__main__":
    main()
