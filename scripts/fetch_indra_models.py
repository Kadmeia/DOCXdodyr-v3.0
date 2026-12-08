"""Download the Indra OCR models bundled with the Windows build, pinned and verified.

The files are build inputs only and are never committed. Their licence
(``LICENSE``, a modified OpenRAIL-M) travels with them into the application.
"""
import argparse
import hashlib
from pathlib import Path
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = ROOT / 'resources' / 'indra_models'
# Tag v1.2.0 of the model repository, matching the pinned engine version.
REVISION = 'a04fa100e778192aa54d040a983983c6d3ee4ce5'
BASE_URL = f'https://huggingface.co/datalab-to/indra-ocr/resolve/{REVISION}/'
# The set the engine downloads itself with the formula models turned off.
MODEL_FILES = {
    'LICENSE': 'b6be9042dce439368b606444256cd97624a97c67dfae33957b87c3a0b461ae03',
    'det.onnx': 'f2bd4cba23e9c328cf7ec824634e423e191a2c6aacbbf35c62bd79dd70f62f59',
    'hw.onnx': 'a93343c37e5566669252b718145bc6419b359a3bc44c4e22121a12a6d76fec4a',
    'lm.npz': 'c5846a4fd7b56419a75d9555a8372fcacf922e88b7b5bf514658f16614f8b6de',
    'lm_cjk.npz': '6d64f13f4f90f4e529bd63340c6df76238d007feaef2abb903d8cd28d92bc2f3',
    'lm_world.npz': '34df5e74a2fcbb9cf5e7f360a559375ffa2e04d2d2943a42308c177bcb444d5d',
    'math_span.json': '6b9e00d9c590e62cca0ca13e3bcf7be4438744af14df08ba93e74e2353856d62',
    'math_span.onnx': '3a2cf3522a5b2328978e3960c1f3f3534bc277331413d1f669dac30470beb05d',
    'meta.json': '8c28c6f0aeb81fa23b39ba4e5a89279a19755719fde5b948e0c8dacd71700115',
    'order.onnx': '39e88629bca761896834379e33e65ffbf5a4b92bb937d60a73797cf8d23a7fc0',
    'orient.onnx': '20eaf670f55a7cf9facfe1bdd6c7b8e40be75bbf4d48a3df43f66aa3bbd874fd',
    'rec.onnx': 'f70335cbbe4162130a414d6c360857f05b6380d4f9af5d8980685508be7bb0f7',
    'rec_cjk.onnx': 'e4703a817d413713089a078acbb2ba022dc20e6d688abfa1e2ff3a3bcb904f61',
    'rec_hw.onnx': '727feec5fa3f0258e74194e55a6904b9d588a0943e79496b09db24602c9c489b',
    'rec_rtl.onnx': '4e03410c5c8bc403597073b6f33c5f8e3bdcaa51094702ec36e6dfd7b599d267',
    'rec_world.onnx': '050392e23392bee3bd40509689319f204372947d145d10ce4dd3026cf091d544',
    'rotcls.onnx': 'bcc035ac8b60696b1464e6c10d9eaa3e51a8f725617849dd3e1be00fd96c5bcd',
    'script.onnx': 'b6ce4e926e19c243faaf37bd46880398bf2cb4ae56a29e1177a3b017c1280e36',
    'table_verify.json': '3aa1e21044109c17d46842f8306b68c4919e506840fa3a76ba071ca2c850edd9',
    'tsr_refine.onnx': '742c4f35c44935f723e24ec0d41361b0ac7d8de72372c0812a9730356db34f8e',
    'tsr_rel.onnx': '013cc764c34978cf762c59e1c774f643112b8afd7a3409a1ae840da0ff8f59fc',
    'tsr_split.onnx': '1df1e71a0da41251d3da15f1e61b9426ab9b83454674e8a5f43ac1461d309454',
}
ATTEMPTS = 3


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def verify(directory=DEFAULT_DIR, files=MODEL_FILES):
    """Names of the files that are missing or differ from their pinned hash."""
    directory = Path(directory)
    return [name for name, digest in files.items()
            if not (directory / name).is_file() or _sha256(directory / name) != digest]


def _download(url, target, opener):
    for attempt in range(ATTEMPTS):
        try:
            with opener(url, timeout=120) as response, open(target, 'wb') as stream:
                while chunk := response.read(1 << 20):
                    stream.write(chunk)
            return
        except OSError:
            if attempt == ATTEMPTS - 1:
                raise
            time.sleep(5 * (attempt + 1))


def fetch(directory=DEFAULT_DIR, files=MODEL_FILES, opener=urllib.request.urlopen):
    """Make ``directory`` hold exactly the pinned content of every listed file."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name in verify(directory, files):
        partial = directory / f'{name}.part'
        try:
            _download(BASE_URL + name, partial, opener)
            if _sha256(partial) != files[name]:
                raise RuntimeError(f'Downloaded OCR model does not match its pinned SHA-256: {name}')
            partial.replace(directory / name)
        finally:
            partial.unlink(missing_ok=True)
    return directory


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dir', type=Path, default=DEFAULT_DIR)
    args = parser.parse_args()
    fetch(args.dir)
    print(f'OCR models verified: {len(MODEL_FILES)} files')
