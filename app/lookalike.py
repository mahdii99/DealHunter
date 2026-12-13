"""Look-alike search in the local brands' products: "شبهها". Each product picture gets a fingerprint (512 numbers from a
small free picture model, MobileCLIP-S0, Apple's, run with onnxruntime) on GitHub's machines when the brands are read;
a shopper's photo gets one on the server, and the products whose fingerprints are closest look most like it.

The same model file and the same preparation of the picture are used in both places (this module), or the numbers
wouldn't compare. The 8-bit model is NOT used: its fingerprints were no better than chance in our check
(2026-12-13: 8 of 40 nearest products of the same kind, against 27 of 40 for this one).

Server cost: the model is loaded on the first look-alike photo (~110 MB, ~0.05 s a photo on one full CPU) and let go
after LOOK_IDLE seconds without one; the fingerprints of the products on the page are held as 8-bit numbers
(~0.5 KB a product). LOOK_ALIKE=0 turns it all off."""
import base64
import hashlib
import io
import logging
import os
import secrets
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

ENABLED = os.getenv("LOOK_ALIKE", "1") != "0"
MODEL_URL = ("https://huggingface.co/Xenova/mobileclip_s0/resolve/757d59c9c6870a76a4b0306f05f5061bca15c39f"
             "/onnx/vision_model.onnx")
MODEL_SHA256 = "17d3c037b1d488c10c50e09f6009ea5a198caef4e0e8f4ea5617b7cb2d067ac0"
MODEL_PATH = Path(os.getenv("LOOK_MODEL", str(Path(__file__).resolve().parent.parent / "data" / "look_model.onnx")))
SIDE = 256          # the model's picture size
DIM = 512           # numbers in a fingerprint
LOOK_IDLE = 900     # seconds without a look-alike photo after which the server lets the model go
INDEX_SECONDS = 3 * 3600  # the products' fingerprints are read again this often (brands are read twice a day)
TOKEN_SECONDS = 2 * 3600  # how long a shopper's look-alike list can be opened (/brands?look=...)
KIND_BONUS = 0.04   # the same kind of clothes as the photo (when the photo's kind is known) comes a bit first
GENDER_MALUS = 0.08  # a product for the other gender (photo of a men's jacket, women's jacket) a bit later

_lock = threading.Lock()
_model: dict = {"session": None, "used": 0.0}
_index: dict = {"at": 0.0, "urls": [], "kinds": [], "genders": [], "mat": None}
_tokens: dict[str, tuple[float, list[str]]] = {}


def fetch_model(path: Path = MODEL_PATH) -> Path:
    """The model file, downloaded once (Docker build, the brands workflow, or the first use)."""
    if path.exists() and path.stat().st_size > 1_000_000:
        return path
    import httpx
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    with httpx.stream("GET", MODEL_URL, follow_redirects=True, timeout=120) as r:
        r.raise_for_status()
        h = hashlib.sha256()
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(1 << 16):
                h.update(chunk)
                f.write(chunk)
    if h.hexdigest() != MODEL_SHA256:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"look-alike model: unexpected file ({h.hexdigest()})")
    tmp.replace(path)
    return path


def _session():
    with _lock:
        if _model["session"] is None:
            import onnxruntime as ort
            o = ort.SessionOptions()
            # the free server has a tenth of a CPU: more threads only fight for it (GitHub's machines: LOOK_THREADS=0,
            # every core)
            o.intra_op_num_threads = int(os.getenv("LOOK_THREADS", "1"))
            o.inter_op_num_threads = 1
            o.enable_cpu_mem_arena = False  # memory goes back when the model is let go
            _model["session"] = ort.InferenceSession(str(fetch_model()), o, providers=["CPUExecutionProvider"])
        _model["used"] = time.time()
        return _model["session"]


def let_go_if_idle(now: float | None = None) -> bool:
    """Frees the model's memory after LOOK_IDLE seconds unused (the clock calls this)."""
    with _lock:
        if _model["session"] is not None and (now or time.time()) - _model["used"] > LOOK_IDLE:
            _model["session"] = None
            return True
    return False


def prepare(data: bytes):
    """A picture's bytes as the model wants them: RGB, shortest side 256 (bicubic), the middle 256 x 256, 0-1."""
    import numpy as np
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    im.draft("RGB", (SIDE * 2, SIDE * 2))  # a big JPEG is decoded at a smaller size (less memory and CPU)
    im = im.convert("RGB")
    w, h = im.size
    k = SIDE / min(w, h)
    im = im.resize((max(SIDE, round(w * k)), max(SIDE, round(h * k))), Image.BICUBIC)
    w, h = im.size
    left, top = (w - SIDE) // 2, (h - SIDE) // 2
    im = im.crop((left, top, left + SIDE, top + SIDE))
    return (np.asarray(im, dtype=np.float32) / 255.0).transpose(2, 0, 1)


def fingerprints(pictures: list[bytes]) -> list:
    """One unit-length fingerprint (numpy float32, DIM numbers) per picture; None for a picture that can't be read."""
    import numpy as np
    ready, where = [], []
    for i, data in enumerate(pictures):
        try:
            ready.append(prepare(data))
            where.append(i)
        except Exception:  # not a picture, or one PIL can't open
            continue
    out: list = [None] * len(pictures)
    if not ready:
        return out
    s = _session()
    vecs = s.run(None, {s.get_inputs()[0].name: np.stack(ready)})[0].astype(np.float32)
    vecs /= np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-6)
    for i, v in zip(where, vecs):
        out[i] = v
    return out


def pack(vec) -> str:
    """A fingerprint as text for the database: 8-bit numbers (x127), base64 (684 characters)."""
    import numpy as np
    return base64.b64encode(np.clip(np.round(vec * 127), -127, 127).astype(np.int8).tobytes()).decode()


def unpack(text: str):
    import numpy as np
    return np.frombuffer(base64.b64decode(text), dtype=np.int8)


def load_index(rows: list[tuple[str, str, str, str]]) -> int:
    """The fingerprints of the products on the page: rows of (url, packed fingerprint, kind, gender)."""
    import numpy as np
    good = [r for r in rows if r[1] and len(r[1]) == 684]
    mat = np.stack([unpack(r[1]) for r in good]) if good else np.zeros((0, DIM), dtype=np.int8)
    _index.update(at=time.time(), urls=[r[0] for r in good], kinds=[r[2] for r in good],
                  genders=[r[3] for r in good], mat=mat)
    return len(good)


INDEX_EMPTY_SECONDS = 600  # an empty list (fingerprints not made yet) is read again soon, not after 3 hours


def index_stale() -> bool:
    if _index["mat"] is None:
        return True
    return time.time() - _index["at"] > (INDEX_SECONDS if len(_index["mat"]) else INDEX_EMPTY_SECONDS)


def similar(vec, kind: str = "", gender: str = "", n: int = 60) -> list[tuple[str, float]]:
    """The products that look most like this fingerprint (a unit fingerprint x127): [(url, score)], best first."""
    import numpy as np
    mat = _index["mat"]
    if mat is None or not len(mat):
        return []
    q = vec.astype(np.float32) / (127.0 * 127.0)  # (both sides are 8-bit x127: the score is the cosine, -1..1)
    scores = np.empty(len(mat), dtype=np.float32)
    for a in range(0, len(mat), 4096):  # (a few MB at a time, not the whole list as 32-bit numbers)
        scores[a:a + 4096] = mat[a:a + 4096].astype(np.float32) @ q
    if kind:
        scores += KIND_BONUS * np.fromiter((k == kind for k in _index["kinds"]), dtype=np.float32, count=len(mat))
    if gender in ("men", "women"):
        scores -= GENDER_MALUS * np.fromiter((g not in ("", gender) for g in _index["genders"]), dtype=np.float32,
                                             count=len(mat))
    top = np.argsort(-scores)[:n]
    return [(_index["urls"][i], float(scores[i])) for i in top]


def has_index() -> bool:
    """Fingerprints of the products were loaded (or are due to be read again): a look-alike list can be made."""
    return index_stale() or bool(len(_index["mat"]))


def new_token() -> str:
    return secrets.token_urlsafe(8)


def keep(token: str, urls: list[str]) -> None:
    now = time.time()
    for t in [t for t, (at, _) in _tokens.items() if now - at > TOKEN_SECONDS]:
        _tokens.pop(t, None)
    _tokens[token] = (now, urls)


def remember(urls: list[str]) -> str:
    """A short name for this shopper's look-alike list, so /brands?look=<it> can show it (and filter it)."""
    token = new_token()
    keep(token, urls)
    return token


def recall(token: str) -> list[str] | None:
    hit = _tokens.get(token or "")
    return hit[1] if hit and time.time() - hit[0] <= TOKEN_SECONDS else None


if __name__ == "__main__":  # python -m app.lookalike fetch (the Docker build downloads the model once)
    print(fetch_model())
