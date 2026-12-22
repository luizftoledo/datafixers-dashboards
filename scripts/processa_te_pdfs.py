#!/usr/bin/env python3
"""Extração incremental e gratuita (pdftotext/Tesseract). Sem chamadas a IA/D1."""
import datetime
import json
import os
import subprocess
import tempfile
import urllib.request
from collections import Counter
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
RELS_FILE=ROOT/'relatorios-trabalho-escravo/data/relatorios.json'
OUT_FILE=ROOT/'relatorios-trabalho-escravo/data/relatorios_ocr.json'
UA='Mozilla/5.0 (compatible; DataFixers public report index)'

def now():
    return datetime.datetime.now(datetime.timezone.utc)

def download(url):
    req=urllib.request.Request(url,headers={'User-Agent':UA})
    with urllib.request.urlopen(req,timeout=90) as r:
        data=r.read(50*1024*1024+1)
    if len(data)>50*1024*1024:
        raise ValueError('PDF muito grande')
    if not data.startswith(b'%PDF-'):
        raise ValueError('Resposta não é PDF')
    return data

def extract_pdf(pdf,max_pages=3):
    with tempfile.TemporaryDirectory(prefix='te-ocr-') as folder:
        p=Path(folder)
        document=p/'in.pdf'
        document.write_bytes(pdf)
        result=subprocess.run(['pdftotext','-f','1','-l',str(max_pages),'-layout',str(document),'-'],capture_output=True,timeout=90)
        text=result.stdout.decode('utf-8',errors='replace').strip()
        if len(text)>=100:
            return text,'pdftotext'
        subprocess.run(['pdftoppm','-png','-r','160','-f','1','-l',str(max_pages),str(document),str(p/'p')],capture_output=True,check=True,timeout=120)
        pages=[]
        for page in sorted(p.glob('p-*.png')):
            result=subprocess.run(['tesseract',str(page),'stdout','-l','por','--psm','6'],capture_output=True,check=True,timeout=90)
            pages.append(result.stdout.decode('utf-8',errors='replace'))
        text='\n\n'.join(pages).strip()
        if len(text)<100:
            raise ValueError('OCR retornou menos de 100 caracteres')
        return text,'tesseract'

def eligible(row):
    if row.get('text_ocr') or row.get('dados'):
        return False
    if row.get('tentativas',0)>=3:
        return False
    last=row.get('ultima_tentativa')
    if last:
        return (now()-datetime.datetime.fromisoformat(last)).total_seconds()>=7*86400
    return True

def persist(rows,source):
    c=Counter(r.get('status_processamento') for r in rows)
    out={'processed_at':now().isoformat(),'extracted_at':source.get('extracted_at'),
         'total':len(rows),'contagem_processamento':dict(c),'relatorios':rows}
    tmp=OUT_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps(out,ensure_ascii=False,indent=2))
    tmp.replace(OUT_FILE)

def reconcile(source,old):
    cache={r['url']:r for r in old}
    rows=[]
    for r in source['relatorios']:
        cached=cache.pop(r['url'],{})
        extras={k:v for k,v in cached.items() if k not in r}
        row={**extras,**r}
        if row.get('dados'):
            row['status_processamento']='resumo_disponivel'
        elif row.get('text_ocr'):
            row['status_processamento']='texto_disponivel'
        elif row.get('erro'):
            row['status_processamento']='falha'
        else:
            row['status_processamento']='pendente'
        rows.append(row)
    # Preserva resumos e registros históricos mesmo quando uma URL sai do índice.
    for r in cache.values():
        rows.append({**r,'fora_listagem_atual':True})
    return rows

def main():
    source=json.loads(RELS_FILE.read_text())
    old=json.loads(OUT_FILE.read_text()).get('relatorios',[]) if OUT_FILE.exists() else []
    rows=reconcile(source,old)
    limit=int(os.environ.get('LIMIT','30'))
    if limit<0 or limit>100:
        raise ValueError('LIMIT deve ser entre 0 e 100 (0 apenas reconcilia o inventário)')
    # Repara falhas antigas em primeiro lugar, depois novos relatórios por ano.
    pending=sorted([r for r in rows if eligible(r)],key=lambda r:(0 if r.get('erro') else 1,-(r.get('ano') or 0),r.get('op_num') or 0))[:limit]
    persist(rows,source)
    for i,row in enumerate(pending,1):
        row['tentativas']=row.get('tentativas',0)+1
        row['ultima_tentativa']=now().isoformat()
        try:
            text,method=extract_pdf(download(row['url']))
            row.update(text_ocr=text[:15000],metodo_extracao=method,paginas_maximas=3,status_processamento='texto_disponivel')
            row.pop('erro',None)
        except Exception as e:
            row.update(status_processamento='falha',erro=type(e).__name__+': '+str(e)[:100])
        print(f'{i}/{len(pending)}: {row["status_processamento"]}: {row["titulo"][:80]}',flush=True)
        if i%5==0:
            persist(rows,source)
    persist(rows,source)
    print(dict(Counter(r.get('status_processamento') for r in rows)),flush=True)

if __name__=='__main__':
    main()
