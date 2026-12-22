#!/usr/bin/env python3
"""Inventário paginado de relatórios de fiscalização do MTE. Não baixa PDFs."""
import datetime
import html
import json
import os
import re
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qs

ROOT_PAGE = "https://www.gov.br/trabalho-e-emprego/pt-br/assuntos/inspecao-do-trabalho/areas-de-atuacao/copy_of_combate-ao-trabalho-escravo-e-analogo-ao-de-escravo"
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "relatorios-trabalho-escravo" / "data"
UA = 'Mozilla/5.0 (compatible; DataFixers public report index)'
LINKS = re.compile(r'<a\b[^>]*\bhref=["\x27]([^"\x27]+)["\x27][^>]*>(.*?)</a>', re.I | re.S)

def fetch(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=90) as r:
                return r.read().decode('utf-8', errors='replace')
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)

def strip_tags(s):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', '', s))).strip()

def canonical(url, base):
    u = urlsplit(urljoin(base, html.unescape(url)))
    path = re.sub(r'/view/?$', '', u.path)
    return urlunsplit((u.scheme, u.netloc, path, '', ''))

def is_pdf(url):
    u = urlsplit(url)
    return u.scheme == 'https' and u.netloc == 'www.gov.br' and u.path.lower().endswith('.pdf')

def parse_meta(text, url, idx=''):
    op = re.search(r'\bOp[\s.\-]*(\d+)[\s.\-]+de[\s\-]+(\d{4,6})(?!\d)', text+' '+url, re.I)
    ufs = sorted(set(re.findall(r'\b(?:AC|AL|AP|AM|BA|CE|DF|ES|GO|MA|MT|MS|MG|PA|PB|PE|PI|RJ|RN|RS|RO|RR|SC|SP|SE|TO)\b', text)))
    year = re.search(r'(?:operacoe?s?|relatorios?[\s\-_]op)[\s\-_]+?(\d{4})',url+' '+idx,re.I)
    if op:
        valid = 1990 <= int(op[2]) <= datetime.date.today().year
        return {'ano': int(op[2]) if valid else (int(year[1]) if year else None), 'op_num':int(op[1]), 'tipo':'operacao_especifica','ufs':ufs, **({} if valid else {'ano_titulo_invalido':op[2]})}
    return {'ano': int(year[1]) if year else None, 'op_num':None,'tipo':'consolidado_anual' if year else 'outro','ufs':ufs}

def record(raw, text, origin):
    url = canonical(raw,ROOT_PAGE if origin=='pagina_principal' else origin)
    titulo = re.sub(r'\(?clique\s+aqui\)?\.?', '', strip_tags(text), flags=re.I)
    titulo = re.sub(r'^\s*[-–•]\s*', '', titulo).strip().rstrip(';').strip()
    titulo = re.sub(r'\.pdf$', '', titulo, flags=re.I)
    if not titulo:
        titulo = urlsplit(url).path.rsplit('/',1)[-1]
    return {'titulo':titulo,'url':url,'origem':origin,**parse_meta(titulo,url,origin)}

def crawl_index(idx, fetcher=fetch):
    # O Plone serve 20 itens por padrão. Solicita lote grande e segue toda
    # paginação que ainda existir na resposta (sem depender do texto do link).
    queue = [idx+'?b_size:int=1000']
    visited = set()
    docs = {}
    while queue:
        page = queue.pop(0)
        if page in visited:
            continue
        if len(visited) >= 200:
            raise RuntimeError(f'Paginação excedeu 200 páginas: {idx}')
        visited.add(page)
        body = fetcher(page)
        for raw,text in LINKS.findall(body):
            absolute = urljoin(idx, html.unescape(raw))
            url = canonical(absolute,idx)
            if is_pdf(url):
                docs.setdefault(url,record(raw,text,idx))
            elif url==idx and any(k.startswith('b_start') for k in parse_qs(urlsplit(absolute).query)):
                if absolute not in visited and absolute not in queue:
                    queue.append(absolute)
    if not docs:
        raise RuntimeError(f'Nenhum PDF no índice: {idx}')
    print(f'{idx.rsplit("/",1)[-1]}: {len(docs)} PDFs em {len(visited)} página(s)',flush=True)
    return list(docs.values())

def collect(fetcher=fetch):
    home = fetcher(ROOT_PAGE)
    indices = set()
    direct = {}
    # Mantém o título contextual dos relatórios anteriores aos índices anuais.
    for paragraph in re.findall(r'<p\b[^>]*>(.*?)</p>',home,re.I|re.S):
        for raw,text in LINKS.findall(paragraph):
            url = canonical(raw,ROOT_PAGE)
            if '/operacoe' in url or '/relatorios-op-' in url or '/op-' in url:
                if is_pdf(url):
                    direct[url] = record(raw,paragraph,'pagina_principal')
                elif re.search(r'/(?:copy_of_)?(?:operacoe?s?|relatorios-op)-\d{4}$',url) and urlsplit(url).netloc=='www.gov.br':
                    indices.add(url)
    if not indices:
        raise RuntimeError('Nenhum índice anual encontrado; não substituir o inventário anterior')
    print(f'{len(indices)} índices; {len(direct)} PDFs diretos',flush=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        for rows in pool.map(lambda idx:crawl_index(idx,fetcher),sorted(indices)):
            for row in rows:
                direct.setdefault(row['url'],row)
    return sorted(direct.values(),key=lambda r:(-(r['ano'] or 0),r['op_num'] or 999999,r['url']))

def main():
    final = collect()
    prev_path = OUT/'relatorios.json'
    if prev_path.exists():
        prev = json.loads(prev_path.read_text()).get('relatorios',[])
        # Não publicar uma redução brusca que esconda falhas temporárias do site.
        old_urls = {r['url'] for r in prev}
        new_urls = {r['url'] for r in final}
        # Uma fonte retirada deve ser investigada, não descartada automaticamente.
        missing = old_urls-new_urls
        if missing:
            print(f'{len(missing)} PDFs anteriormente coletados fora da listagem atual; preservados',flush=True)
            final += [{**r,'fora_listagem_atual':True} for r in prev if r['url'] in missing]
    out = {'extracted_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'source_url':ROOT_PAGE,
           'total':len(final),'total_listados':sum(not r.get('fora_listagem_atual') for r in final),'relatorios':final}
    OUT.mkdir(parents=True,exist_ok=True)
    tmp=prev_path.with_suffix('.tmp')
    tmp.write_text(json.dumps(out,ensure_ascii=False,indent=2))
    tmp.replace(prev_path)
    print('Total:',len(final),'Por ano:',dict(Counter(r['ano'] for r in final)),flush=True)

if __name__=='__main__':
    main()
