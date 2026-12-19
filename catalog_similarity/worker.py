"""Rank every candidate with the PHP matcher exported by the catalog."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import struct
import subprocess as sp

HERE = Path(__file__).resolve().parent


def records(src, width):
    last = 0
    while header := src.read(8):
        identity, n = struct.unpack('<II', header)
        body = src.read(n*width)
        if identity <= last or len(body) != n*width:
            raise ValueError('Invalid record sequence')
        last = identity
        yield identity, header + body


def score(work, exe, shard, partitions, cpus):
    # Build the in-memory inverted lists just once per job. Split the ordered
    # source records for independent PHP processes and merge in the same order.
    workers = min(cpus, 4)
    print('Computing partition', shard, 'on', cpus, 'cores', flush=True)
    with (work/'raw').open('wb') as dst:
        sp.run([exe,work/'catalog',str(shard),str(partitions)],stdout=dst,
               env={'PATH':os.environ['PATH'],'OMP_NUM_THREADS':str(cpus)},check=True)
    paths = [work/f'input-{i}' for i in range(workers)]
    parts = [p.open('wb') for p in paths]
    count = 0
    try:
        with (work/'raw').open('rb') as src:
            for identity, row in records(src,4):
                if identity % partitions != shard:
                    raise ValueError('Unexpected source shard')
                parts[count % workers].write(row)
                count += 1
    finally:
        for part in parts:
            part.close()
    def rank(path):
        dest = path.with_suffix('.ranked')
        with path.open('rb') as src, dest.open('wb') as dst:
            sp.run(['php','-d','memory_limit=2048M',HERE/'rank.php',work,work/'profiles',work/'offsets'],
                   stdin=src,stdout=dst,check=True,env={'PATH':os.environ['PATH'],'LANG':'C.UTF-8'})
        return dest
    with ThreadPoolExecutor(workers) as pool:
        results = [p.open('rb') for p in pool.map(rank,paths)]
    output = work/'part.gz'
    try:
        streams = [records(f,12) for f in results]
        with output.open('wb') as compressed, sp.Popen(['gzip','-2c'],stdin=sp.PIPE,stdout=compressed) as proc:
            with proc.stdin as pipe, (work/'raw').open('rb') as candidates:
                for i,(expected,_) in enumerate(records(candidates,4)):
                    identity, row = next(streams[i%workers])
                    if identity != expected:
                        raise ValueError('Source order changed')
                    pipe.write(row)
                if any(next(stream,None) is not None for stream in streams):
                    raise ValueError('Unexpected extra results')
            if proc.wait():
                raise RuntimeError('Output compression failed')
    finally:
        for f in results:
            f.close()
    return output
