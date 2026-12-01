# -*- coding: utf-8 -*-
"""
向量记忆服务（独立进程，端口8083）
- Qdrant 本地文件存储
- bge-small-zh-v1.5 CPU embedding
- 写入：chunk分片+embedding+存向量（带uid/username/timestamp/memory_type/expire_timestamp）
- 检索：带uid过滤+top_k+相似度阈值
- 健康检查/过期清理/按uid删除

启动：python vector_server.py
端口：8083
"""
import os
import sys
# 强制stdout用UTF-8，避免Windows控制台GBK编码导致日志乱码
sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
import time
import re
from fastapi import FastAPI
from pydantic import BaseModel
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams, PointStruct, Filter, FieldCondition, MatchValue
os.environ["TQDM_DISABLE"] = "1"  # 关掉tqdm进度条，避免日志卡住
from sentence_transformers import SentenceTransformer

app = FastAPI(title="vector-server")

# ========== 可配置参数（手动调参用，不用动业务逻辑） ==========
CHUNK_SIZE = 120          # 分片大小（字符数）
CHUNK_OVERLAP = 20        # 分片重叠
TOP_K = 3                  # 每次最多召回几条
SIMILARITY_THRESHOLD = 0.50  # 相似度阈值，低于丢弃
EXPIRE_DAYS = 45           # 记忆过期天数

# ========== 路径 ==========
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QDRANT_PATH = os.path.join(BASE_DIR, "vector_db")
COLLECTION_NAME = "chat_memory"

# ========== 初始化 ==========
print("[vector_server] 加载 embedding 模型 bge-small-zh-v1.5 ...")
embed_model = SentenceTransformer("BAAI/bge-small-zh-v1.5", device="cpu", local_files_only=True)
print("[vector_server] embedding 模型加载完成")

qdrant = QdrantClient(path=QDRANT_PATH)
# 建集合（如果不存在）
try:
    qdrant.get_collection(COLLECTION_NAME)
    print(f"[vector_server] 集合 {COLLECTION_NAME} 已存在")
except Exception:
    qdrant.create_collection(
        collection_name=COLLECTION_NAME,
        vectors_config=VectorParams(size=512, distance=Distance.COSINE),
    )
    print(f"[vector_server] 集合 {COLLECTION_NAME} 已创建")


# ========== 数据模型 ==========
class AddRequest(BaseModel):
    uid: str
    username: str
    text: str               # 要入库的对话文本（一轮对话块）
    memory_type: str = "dialogue"  # dialogue=对话, soliloquy=独白


class SearchRequest(BaseModel):
    uid: str
    query: str              # 当前用户输入，用来检索相关历史
    top_k: int = TOP_K
    threshold: float = SIMILARITY_THRESHOLD


# ========== 工具函数 ==========
def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """把长文本按字符分片，带重叠"""
    text = text.strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks = []
    start = 0
    while start < len(text):
        end = start + size
        chunks.append(text[start:end])
        start = end - overlap
    return chunks


def is_dirty(text: str) -> bool:
    """脏记录过滤：纯表情/重复刷屏/无意义符号不入库"""
    t = text.strip()
    if len(t) < 5:
        return True
    # 纯标点/符号
    if re.match(r"^[，。！？、…~·\s]+$", t):
        return True
    # 重复刷屏（连续相同字符>3次）
    if re.search(r"(.)\1{5,}", t):
        return True
    return False


# ========== 接口 ==========
@app.post("/add")
def add_memory(req: AddRequest):
    """写入对话到向量库"""
    try:
        if is_dirty(req.text):
            return {"code": 0, "msg": "脏记录跳过", "chunks": 0}

        chunks = chunk_text(req.text)
        if not chunks:
            return {"code": 0, "msg": "空文本跳过", "chunks": 0}

        # 生成 embedding
        embeddings = embed_model.encode(chunks, normalize_embeddings=True)

        now_ts = int(time.time())
        expire_ts = now_ts + EXPIRE_DAYS * 86400

        points = []
        for i, chunk in enumerate(chunks):
            # 用文本内容hash做point_id，相同文本自动覆盖，避免重复写入
            point_id = hash(f"{req.uid}_{chunk}") & 0x7FFFFFFFFFFFFFFF
            points.append(PointStruct(
                id=point_id,
                vector=embeddings[i].tolist(),
                payload={
                    "uid": req.uid,
                    "username": req.username,
                    "text": chunk,
                    "create_timestamp": now_ts,
                    "memory_type": req.memory_type,
                    "expire_timestamp": expire_ts,
                }
            ))

        qdrant.upsert(collection_name=COLLECTION_NAME, points=points)
        return {"code": 0, "msg": f"写入{len(chunks)}条chunk", "chunks": len(chunks)}
    except Exception as e:
        print(f"[vector /add 异常] {e}")
        return {"code": -1, "msg": str(e)}


@app.post("/search")
def search_memory(req: SearchRequest):
    """检索：带uid过滤，返回相关历史片段"""
    try:
        # 生成查询向量
        query_vec = embed_model.encode([req.query], normalize_embeddings=True)[0].tolist()

        # 带 uid 过滤的检索
        results = qdrant.query_points(
            collection_name=COLLECTION_NAME,
            query=query_vec,
            query_filter=Filter(
                must=[FieldCondition(key="uid", match=MatchValue(value=req.uid))]
            ),
            limit=req.top_k,
            score_threshold=req.threshold,
            with_payload=True,
        )

        hits = []
        for p in results.points:
            hits.append({
                "text": p.payload.get("text", ""),
                "score": round(p.score, 4),
                "create_ts": p.payload.get("create_timestamp", 0),
            })

        # debug打印
        print(f"\n[向量检索] uid={req.uid} query={req.query[:30]}...")
        print(f"  召回 {len(hits)} 条:")
        for h in hits:
            print(f"    score={h['score']:.3f}  {h['text'][:50]}...")

        return {"code": 0, "hits": hits}
    except Exception as e:
        print(f"[vector /search 异常] {e}")
        return {"code": -1, "msg": str(e), "hits": []}


@app.get("/health")
def health():
    """健康检查"""
    try:
        info = qdrant.get_collection(COLLECTION_NAME)
        return {"code": 0, "status": "ok", "points_count": info.points_count}
    except Exception as e:
        return {"code": -1, "status": "error", "msg": str(e)}


@app.post("/cleanup")
def cleanup_expired():
    """清理过期记忆"""
    try:
        now_ts = int(time.time())
        qdrant.delete(
            collection_name=COLLECTION_NAME,
            points_selector=Filter(
                must=[FieldCondition(key="expire_timestamp", range={"lt": now_ts})]
            )
        )
        return {"code": 0, "msg": "过期清理完成"}
    except Exception as e:
        return {"code": -1, "msg": str(e)}


@app.post("/delete_uid")
def delete_uid(uid: str):
    """按uid删除全部向量"""
    try:
        qdrant.delete(
            collection_name=COLLECTION_NAME,
            points_selector=Filter(
                must=[FieldCondition(key="uid", match=MatchValue(value=uid))]
            )
        )
        return {"code": 0, "msg": f"已删除 {uid} 的全部向量"}
    except Exception as e:
        return {"code": -1, "msg": str(e)}


if __name__ == "__main__":
    import uvicorn
    print(f"[vector_server] 向量服务启动 http://127.0.0.1:8083")
    print(f"[vector_server] Qdrant路径: {QDRANT_PATH}")
    print(f"[vector_server] 参数: chunk_size={CHUNK_SIZE}, top_k={TOP_K}, threshold={SIMILARITY_THRESHOLD}, expire_days={EXPIRE_DAYS}")
    uvicorn.run(app, host="127.0.0.1", port=8083, log_level="info")
