import numpy as np,base64,io,sys,os
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
root=Path(sys.argv[1])
with np.load(root/'examples.npz',allow_pickle=False) as p:
    y=p['train_y'];x=p['train_x'];d=p['train_day']
    vx=p['val_x'];vy=p['val_y']
    assert np.isfinite(y).all() and np.isfinite(vy).all() and d.max()<p['val_day'].min()
    print('size',x.shape,vx.shape,'fields',p['names'])
    for j,ids in enumerate(np.array_split(np.random.default_rng(770).permutation(len(y)),5)):
        buf=io.BytesIO()
        np.savez_compressed(buf,x=x[ids],y=y[ids],day=d[ids],vx=vx,vy=vy,names=p['names'])
        nonce=os.urandom(12)
        target='plans'+str(j)
        (root/(target+'.bin')).write_bytes(nonce+AESGCM(base64.b64decode((root/'trial').read_bytes())).encrypt(nonce,buf.getvalue(),target.encode()))
        print(j,len(ids),buf.tell(),flush=True)
