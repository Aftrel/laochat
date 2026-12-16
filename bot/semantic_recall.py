"""Optional CPU-only retrieval over the bot's existing per-room rolling history."""
import hashlib
import re
import threading
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from run_log import error_fields


# https://huggingface.co/Xenova/bge-small-zh-v1.5 (ONNX conversion of BAAI, MIT)
REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
FILES = {
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
    "onnx/model_int8.onnx": "b9837c19ce154ff0726d398ee77abbc03a7faf0476c6f93016c84e531be7ebb5",
}


def model_dir(root):
    return Path(root) / "recall" / "bge-small-zh-v1.5"


def plain(text):
    # Machine descriptions, attachment metadata and QQ control codes aren't utterances.
    text = re.split(r"\[图片笔记\]|\[群文件\]|\[图片[，未]", text[:300], maxsplit=1)[0]
    text = re.sub(r"https?://\S+|<@[^>]*>|@\S+|\[QQ表情[^\n]*?\]|\[语音转写\]", " ", text)
    return " ".join(text.split())[:150]


def terms(text):
    return set(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]", text.casefold()))


class Encoder:
    def __init__(self, folder):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.np = np
        for name, digest in FILES.items():
            if hashlib.sha256((folder / Path(name).name).read_bytes()).hexdigest() != digest:
                raise ValueError("本地检索模型校验失败")
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=64)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = ort.InferenceSession(str(folder / "model_int8.onnx"), options,
                                            providers=["CPUExecutionProvider"])

    def encode(self, texts):
        np = self.np
        rows = [self.tokenizer.encode(text).ids for text in texts]
        width = max(map(len, rows))
        ids = np.array([row + [0] * (width - len(row)) for row in rows], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": (ids != 0).astype(np.int64),
                "token_type_ids": np.zeros_like(ids)}
        vectors = self.session.run(None, feed)[0][:, 0, :].copy()
        return vectors / np.maximum(1e-8, np.linalg.norm(vectors, axis=1, keepdims=True))


class RoomIndex:
    """Only vectors and local row fingerprints survive between requests."""
    def __init__(self, encoder):
        self.encoder = encoder
        self.lock = threading.Lock()
        self.cache = {}

    def update(self, rows, *, warm=False):
        # The snapshot is already scoped to one room. The history table can contain
        # negative imported sequence numbers and gaps caused by other groups.
        if not rows:
            return
        oldest = rows[0][0]
        missing = []
        for seq, body, sender in reversed(rows):
            if sender is None or sender.startswith("qq-card:"):
                continue
            key = (seq, hash(body))
            if key in self.cache:
                continue
            text = plain(body)
            if len(text) < 4:
                self.cache[key] = None
            else:
                missing.append((key, text))
            if not warm and len(missing) >= 24:
                break
        if missing:
            missing.sort(key=lambda pair: len(pair[1]))
            for pos in range(0, len(missing), 24):
                keys, texts = zip(*missing[pos:pos + 24])
                self.cache.update(zip(keys, self.encoder.encode(texts)))
        if self.cache and min(self.cache)[0] < oldest:
            self.cache = {key: value for key, value in self.cache.items() if key[0] >= oldest}
        if len(self.cache) > 10000:
            # Discard superseded versions and rows absent from this room snapshot.
            live = {(seq, hash(body)) for seq, body, _ in rows[-10000:]}
            self.cache = {k: v for k, v in self.cache.items() if k in live}

    def find(self, archive, question, near_window, *, lexical=(), recall=False):
        text = plain(question)
        features = terms(text)
        if len(features) < 4 or not archive:
            return []
        with self.lock:
            self.update(archive)
            # Score only rows still present in this exact pre-turn snapshot.
            indices, vectors = [], []
            for i, (seq, body, sender) in enumerate(archive):
                if sender is None or sender.startswith("qq-card:"):
                    continue
                vector = self.cache.get((seq, hash(body)))
                if vector is not None:
                    indices.append(i)
                    vectors.append(vector)
            if not vectors:
                return []
            np = self.encoder.np
            query = self.encoder.encode([text])[0]
            scores = np.einsum("ij,j->i", np.stack(vectors), query)
        # A partial word can bridge paraphrases, but common characters are weak evidence.
        # Compute rarity from this snapshot only, never from later turns.
        ranked = scores.argsort()[::-1]
        shortlist = list(ranked[:128])
        local = [p for p in ranked if indices[p] >= len(archive) - near_window] if near_window else []
        if local:
            shortlist.append(local[0])
        matches = {p: features & terms(plain(archive[indices[p]][1])) for p in shortlist}
        corpus = "\n".join(archive[i][1][:150] for i in indices).casefold()
        freq = Counter(corpus)
        for word in features:
            if word.isascii():
                freq[word] = corpus.count(word)
        rare = {w for w in features if freq[w] <= max(2, len(indices) * 0.01)}
        distinctive = {w for w in rare if freq[w] <= max(1, len(indices) * 0.002)}
        if not rare:
            return []
        result = []
        top = set(ranked[:8])
        for p in ranked[:128]:
            overlap = matches[p]
            evidence = len(overlap & rare)
            if len(overlap) < 3 or len(plain(archive[indices[p]][1])) < 5:
                continue
            # A single unusual character is noisy. Accept it only near the top
            # and with stronger semantic support, unless it is exceptionally rare.
            uncommon = overlap & distinctive
            # With little overlap, two rare characters can both come from the
            # same incidental word. Require a stronger match in that case.
            threshold = 0.68 if len(overlap) == 3 else 0.66
            specific = uncommon and p in top and (
                scores[p] >= (0.64 if len(overlap) >= 5 else threshold) or
                (scores[p] >= 0.55 and min(freq[w] for w in uncommon) <= max(1, len(indices) // 1500)))
            if (scores[p] >= threshold and evidence >= 2) or specific:
                result.append((float(scores[p]) + 0.04 * min(3, evidence), indices[p]))
        # Search the part that just fell out of the ambient window separately.
        # Require a clear winner with a distinctive shared term, not just the nearest vector.
        if not lexical and len(local) >= 5:
            p = local[0]
            if scores[p] >= 0.50 and scores[p] - scores[local[1]] >= 0.03 and matches[p] & rare:
                result.append((float(scores[p]) + 0.10, indices[p]))
        # A good hit that's already present is a reason to stop, not to dig further.
        if not result:
            return []
        result.sort(reverse=True)
        best_score, first = result[0]
        if first in lexical:
            return []
        hits = [first]
        for score, i in result[1:]:
            if score < best_score - (0.08 if recall else 0.04):
                break
            if i not in lexical and archive[i][1] != archive[first][1] and (recall or abs(i-first) <= 24):
                hits.append(i)
                break
        return hits


def load_indices(store, root):
    encoder = Encoder(model_dir(root))
    indices = {}
    for room in store.members:
        with closing(store.connect()) as db:
            rows = db.execute("SELECT seq,body,sender FROM messages WHERE room=? ORDER BY seq", (room,)).fetchall()
        index = RoomIndex(encoder)
        index.update(rows, warm=True)
        indices[room] = index
    return indices


def start(store, root, log):
    def prepare():
        begin = time.monotonic()
        try:
            store.semantic = load_indices(store, root)
            log.service("本地语义检索就绪", rooms=len(store.semantic),
                        vectors=sum(v is not None for index in store.semantic.values() for v in index.cache.values()),
                        ms=round(1000 * (time.monotonic() - begin)))
        except Exception as exc:
            log.service("语义检索不可用，沿用关键词", **error_fields(exc))
    if store.members and model_dir(root).is_dir():
        threading.Thread(target=prepare, name="qq-recall", daemon=True).start()
