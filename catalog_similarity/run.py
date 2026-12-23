"""Build final ranked matches from an authenticated catalog publication."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess as sp
import sys
import tempfile
import tarfile
import time
from urllib.request import urlopen

from catalog_pipeline.artifact_crypto import transform

HERE = Path(__file__).resolve().parent
SHARDS = 60
STORES = ('mobile', 'windows', 'itch', 'microsoft', 'ios')  # Same order as normalize.php's STORE_IDS.
FILES = {'catalog-migration/'+name for name in (
    'related-rank.php', 'related-title.php', 'related-text.php', 'description-score.php',
    'related-frequency.json')} | {'public_html/chart/'+name for name in ('game-name-check.php', 'similar-games.php')}
CPUS = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else os.cpu_count() or 1


def download(build, name, digest, work, key):
    """Only public ciphertext travels through release redirects, never API credentials."""
    repo = os.environ['GITHUB_REPOSITORY']
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', repo):
        raise ValueError('Invalid repository')
    url = f'https://github.com/{repo}/releases/download/similarity-{build}/{name}'
    source = work / name
    for i in range(5):
        try:
            with urlopen(url, timeout=120) as response, source.open('wb') as f:
                while block := response.read(1048576):
                    if f.write(block) != len(block) or f.tell() > 128 * 1024**2:
                        raise ValueError('Invalid input size')
            with source.open('rb') as f:
                if hashlib.file_digest(f,'sha256').hexdigest() != digest:
                    raise ValueError('Wrong input digest')
            break
        except (ValueError, OSError):
            if i == 4:
                raise RuntimeError('Failed to verify '+name) from None
            time.sleep(2**i)
    dest = source.with_suffix('.plain')
    transform(source, dest, key, f'similarity/v1/{build}/{name}', decrypt=True)
    source.unlink()
    return dest


def compile_native(name, work):
    exe = work / name
    sp.run(['g++', '-O3', '-march=native', '-std=c++20', '-fopenmp', str(HERE/(name+'.cpp')), '-o', exe], check=True)
    return exe


def normalize(chunk, work):
    out = chunk.with_suffix('.tokens')
    with chunk.open('rb') as src, out.open('wb') as dest:
        sp.run(['php', HERE/'normalize.php', work, out.with_suffix('.profiles')], stdin=src, stdout=dest,
               env={'PATH':os.environ['PATH'], 'LANG':'C.UTF-8'}, check=True)
    chunk.unlink()
    return out


def pack(exe, work, chunks, count):
    weights = json.loads((work/'catalog-migration/related-frequency.json').read_bytes())
    # A previous snapshot may predate a store. Missing terms use the PHP
    # ranker's rare-word weight, never another store's dictionary.
    for store in STORES[2:]:
        weights.setdefault(store, {})
    image = work/'catalog'
    with image.open('wb') as output, sp.Popen([exe], stdin=sp.PIPE, stdout=output) as child:
        with child.stdin as f:
            f.write(struct.pack('<I',sum(len(weights[s]) for s in STORES)))
            for n,store in enumerate(STORES):
                for word,value in weights[store].items():
                    token = word.encode()
                    f.write(struct.pack('<IdI',n,value,len(token))+token)
            for chunk in chunks:
                with chunk.result().open('rb') as src:
                    shutil.copyfileobj(src, f, 1048576)
                chunk.result().unlink()
        if child.wait():
            raise RuntimeError('Token packing failed')
    last = offset = 0
    with (work/'profiles').open('wb') as profiles, (work/'offsets').open('wb') as offsets:
        offsets.write(bytes(12))
        for chunk in chunks:
            file = chunk.result().with_suffix('.profiles')
            with file.open('rb') as f:
                for line in f:
                    identity = int(line[1:line.index(b',')])
                    if identity <= last:
                        raise ValueError('Unsorted profiles')
                    if identity != last+1:
                        offsets.seek(identity*12)
                    offsets.write(struct.pack('<QI',offset,len(line)))
                    profiles.write(line)
                    last = identity
                    offset += len(line)
            file.unlink()
    with image.open('rb') as src:
        src.seek(-8,2)
        if struct.unpack('<II',src.read())[0] != count:
            raise ValueError('Snapshot count mismatch')
    return image


def prepare(work,build,key):
    file = download(build, 'manifest.bin', os.environ['DIGEST'].lower(), work, key)
    meta = json.loads(file.read_bytes())
    if (meta.get('format') != 2 or meta['build'] != build or set(meta['matcher']) != FILES or
            len(meta['parts']) != int(os.environ['PARTS']) or not meta['count']):
        raise ValueError('Invalid publication')
    for name,body in meta['matcher'].items():
        dest = work/name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body.encode())
    compressed = work/'raw.gz'
    with ThreadPoolExecutor(min(CPUS,4)) as pool, compressed.open('wb') as f:
        parts = [pool.submit(download,build,'input-%04d.bin'%i,d,work,key)
                 for i,d in enumerate(meta['parts'])]
        for p in parts:
            with p.result().open('rb') as src:
                shutil.copyfileobj(src,f,1048576)
            p.result().unlink()
    print('Verified encrypted catalog inputs for',meta['count'],'games',flush=True)
    chunks = []
    with ThreadPoolExecutor(CPUS) as pool, gzip.open(compressed,'rb') as rows:
        exe = pool.submit(compile_native,'pack',work)
        while lines := rows.readlines(32*1024**2):
            raw = work/('chunk-%04d.json'%len(chunks))
            with raw.open('wb') as f:
                f.writelines(lines)
            chunks.append(pool.submit(normalize,raw,work))
        compressed.unlink()
        image = pack(exe.result(), work, chunks, meta['count'])
    with sp.Popen(['zstd','-T0','-4','-o',work/'image.zst'],stdin=sp.PIPE) as z:
        with z.stdin, tarfile.open(fileobj=z.stdin,mode='w|') as archive:
            for name in sorted(ARCHIVE):
                archive.add(work/name,arcname=name,recursive=False)
        if z.wait():
            raise RuntimeError('Profile compression failed')
    transform(work/'image.zst','ready.bin',key,f'similarity/v1/{build}/ready.bin')


ARCHIVE = FILES | {'catalog','profiles','offsets'}


def unpack(work):
    remaining = ARCHIVE.copy()
    with sp.Popen(['zstd','-dc',work/'image.zst'],stdout=sp.PIPE) as z:
        with z.stdout, tarfile.open(fileobj=z.stdout, mode='r|') as archive:
            for obj in archive:
                if obj.name not in remaining or not obj.isfile() or obj.size < 0:
                    raise ValueError('Invalid prepared file')
                remaining.remove(obj.name)
                path = work/obj.name
                path.parent.mkdir(parents=True,exist_ok=True)
                with archive.extractfile(obj) as f, path.open('xb') as target:
                    shutil.copyfileobj(f,target,1048576)
            while z.stdout.read(1048576):
                pass
        if z.wait() or remaining:
            raise RuntimeError('Incomplete prepared data')


def worker(work,build,key,n):
    if not 0<=n<SHARDS:
        raise ValueError('Bad shard')
    with ThreadPoolExecutor(1) as pool:
        exe = pool.submit(compile_native,'index',work)
        transform('ready.bin',work/'image.zst',key,f'similarity/v1/{build}/ready.bin',decrypt=True)
        unpack(work)
    from catalog_similarity.worker import score
    output = score(work,exe.result(),n,SHARDS,CPUS)
    name = f'part-{n}.bin'
    transform(output,name,key,f'similarity/v1/{build}/{name}')


if __name__ == '__main__':
    os.umask(0o077)
    build = os.environ['BUILD']
    if not re.fullmatch('[a-f0-9]{32}',build):
        raise ValueError('Invalid build identity')
    key = os.environ.pop('STEAM_SYNC_TOKEN')
    os.environ.pop('GH_TOKEN',None)
    with tempfile.TemporaryDirectory() as folder:
        if sys.argv[1:] == ['prepare']:
            prepare(Path(folder),build,key)
        elif len(sys.argv)==3 and sys.argv[1]=='worker':
            worker(Path(folder),build,key,int(sys.argv[2]))
        else:
            raise ValueError('Invalid build phase')
