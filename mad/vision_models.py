"""Download optional local MAD models, with pinned revisions and digests."""
import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen, Request
import time

ROOT = Path(__file__).resolve().parent.parent/'models'/'mad'
CLIP = 'Xenova/clip-vit-base-patch32/resolve/6b7c523703ae26e39be4b03774966f8571c7f523/'
FACE = 'deepghs/anime_face_detection/resolve/784dc4c0bb692351ddcdbe6131a050b17d3025d5/'
OCR_URL='https://files.pythonhosted.org/packages/ba/12/1e5497183bdbe782dbb91bad1d0d2297dba4d2831b2652657f7517bfc6df/rapidocr_onnxruntime-1.4.4-py3-none-any.whl'
OCR_WHEEL_SHA='971d7d5f223a7a808662229df1ef69893809d8457d834e6373d3854bc1782cbf'
FILES = {
    'text_detect.onnx':(OCR_URL,4745517,'d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9'),
    'face.onnx':(FACE+'face_detect_v1.4_n/model.onnx',12102558,'fd860b650a4377046842c3cd80d01b0b408bdfbdb4acee5759630f82c6ef04a9'),
    'vision.onnx':(CLIP+'onnx/vision_model_quantized.onnx',89117001,'583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299'),
    'text.onnx':(CLIP+'onnx/text_model_quantized.onnx',64504507,'73baab855d406190da9faa498cfedf65f15cf309f4cc7385b7b032e6d08e5c3a'),
    'tokenizer.json':(CLIP+'tokenizer.json',2224119,'f7f3b7af117d467b58374797691a6438d3e6b9e9cef800dfd5dced7f697a90cd'),
}


@lru_cache(maxsize=16)
def _digest(path, mtime):
    return sha256(path.read_bytes()).hexdigest()


def ready(name):
    p=ROOT/name
    _,size,digest=FILES[name]
    return p.is_file() and p.stat().st_size==size and _digest(p,p.stat().st_mtime_ns)==digest


def _source(url):
    if url!=OCR_URL:
        return urlopen(Request('https://huggingface.co/'+url,headers={'User-Agent':'Utatsumugi/1.0'}),timeout=120)
    with urlopen(url,timeout=120) as request:
        wheel=request.read(14915193)
    if sha256(wheel).hexdigest()!=OCR_WHEEL_SHA:
        raise ValueError('RapidOCR 校验失败')
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        return io.BytesIO(archive.read('rapidocr_onnxruntime/models/ch_PP-OCRv4_det_infer.onnx'))


def install(report=print):
    ROOT.mkdir(parents=True,exist_ok=True)
    def one(name):
        if ready(name):
            return
        url,size,expected=FILES[name]
        for attempt in range(3):
            temp=None
            try:
                report('下载 '+name)
                with _source(url) as src, NamedTemporaryFile(dir=ROOT,delete=False) as dst:
                    temp=Path(dst.name)
                    h=sha256()
                    while block:=src.read(512*1024):
                        if dst.tell()+len(block)>size:
                            raise ValueError(name+' 大小不匹配')
                        h.update(block)
                        dst.write(block)
                if temp.stat().st_size!=size or h.hexdigest()!=expected:
                    raise ValueError(name+' 校验失败')
                report(name+' '+h.hexdigest())
                for trial in range(30):
                    try:
                        temp.replace(ROOT/name)
                        break
                    except PermissionError:
                        if trial == 29:
                            raise
                        time.sleep(.25)
                return
            except (OSError,ValueError) as exc:
                report(name+' '+str(exc))
                if attempt==2:
                    raise
                time.sleep(1+attempt)
            finally:
                if temp:
                    try:
                        temp.unlink(missing_ok=True)
                    except PermissionError:
                        pass
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(one,FILES))


if __name__=='__main__':
    install()
