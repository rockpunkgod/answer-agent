"""Verify decoded pixels and stored clean-image digest of completed Youdao responses, entirely offline."""
from hashlib import sha256
from pathlib import Path
from PIL import Image
import base64,io,json,sys,subprocess

def main():
    exe,home=map(Path,sys.argv[1:3]);expected=[];files=[]
    for f in sorted((home/'youdao-erase').glob('*.response.json')):
        response=json.loads(f.read_bytes())
        image=f.parent/(f.name.removesuffix('.response.json')+'.png')
        if not image.is_file() or str(response.get('errorCode'))!='0':continue
        with Image.open(io.BytesIO(base64.b64decode(response['eraseEnhanceImg']))) as raw:
            output=io.BytesIO();raw.save(output,'PNG')
            original=sha256(output.getvalue()).hexdigest()
            assert original==sha256(image.read_bytes()).hexdigest()
            expected.append([original,sha256(raw.convert('RGB').tobytes()).hexdigest()])
            files.append(str(f))
    p=subprocess.run([exe],input=json.dumps(files).encode(),capture_output=True)
    if p.returncode:raise RuntimeError(p.stderr.decode(errors='replace')[-500:])
    actual=json.loads(p.stdout);d=[(i,[j for j in range(2) if a[j]!=b[j]]) for i,(a,b) in enumerate(zip(expected,actual,strict=True)) if a!=b]
    print(json.dumps(dict(completed=len(files),matching=len(files)-len(d),difference=d[:5])),flush=True)
    assert files and not d
if __name__=='__main__':main()
