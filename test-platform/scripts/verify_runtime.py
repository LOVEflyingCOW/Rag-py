"""部署验收脚本: 对着一个正在运行的 RAG-PY 实例, 把安全修复和关键行为实际跑一遍

pytest 契约测试走的是进程内的 ASGI transport; 这个脚本走真实 HTTP, 所以能验证 pytest 碰不到的东西:
真实的 uvicorn 进程、数据库驱动、Redis / Celery 是否真的接上、重启之后状态是否正确。

用法 (在装有开发依赖的环境里, 例如项目 venv):
    python test-platform/scripts/verify_runtime.py --base-url http://127.0.0.1:8000 --db <数据库> [--stage main]

    --db    服务端用的数据库: SQLite 文件路径, 或者 SQLAlchemy 连接串
            (postgresql://user:pass@host:port/db)。脚本要直接查库核对令牌哈希、审计记录、分块数量。
    --stage main            (默认) 冒烟、业务流程、越权隔离、安全复现、行为修复 —— 约 3 分钟
                            (里面有两处等待限流窗口翻页, 各 61 秒)
    --stage before_restart  对刚跑完 main 的那个进程执行: 让缓存是热的, 然后删除一篇文档
    --stage after_restart   重启服务 (同一个数据库, 新进程) 之后执行: 被删除的文档仍然搜不到

    完整一轮:
        python verify_runtime.py --base-url ... --db ...                      # main
        python verify_runtime.py --base-url ... --db ... --stage before_restart
        <重启服务>
        python verify_runtime.py --base-url ... --db ... --stage after_restart

脚本会在目标库里创建用户、知识库、文档和一条 webhook 渠道 (名字都带时间戳), 只对测试 / 演示环境使用。
退出码: 0 全部通过, 1 有失败项。每项结果以 PASS / FAIL / INFO 行输出。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

from pathlib import Path

import httpx

from sqlalchemy import create_engine
from sqlalchemy import text as _sql_text


PW = "Str0ng-Passw0rd!"
BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
CTX_FILE = Path(tempfile.gettempdir()) / "ragpy-verify-ctx.json"

# 回归用的样例文档 (英文两篇验证向量 / 关键词检索, 中文一篇验证中文问句靠关键词覆盖率被检索到)
DOCS = {
    "vector_search.txt": (
        "Vector search stores text embeddings in an index such as FAISS or pgvector and finds the nearest "
        "neighbours by cosine similarity. It is fast because approximate nearest neighbour algorithms avoid "
        "scanning every vector."
    ),
    "rag.txt": (
        "Retrieval-augmented generation combines a retriever with a large language model. The retriever fetches "
        "relevant passages from a knowledge base, and the model writes an answer grounded in those passages with citations."
    ),
    "ratelimit.txt": (
        "Rate limiting protects an API by restricting how many requests a client may make within a time window, "
        "for example 30 requests per minute for anonymous callers."
    ),
}
CN_DOC = ("退款政策.txt", "退款政策：客户可以在购买后三十天内申请退货，退款将原路退回到原来的支付方式。")
UNRELATED_QUESTION = "谁赢了昨天的足球比赛？"


class Verifier:
    def __init__(self, base_url: str, db: str):
        self.base = base_url.rstrip("/")
        self.api = self.base + "/api/v1"
        self.db = db
        self.c = httpx.Client(base_url=self.base, timeout=90)
        self.results = {"PASS": 0, "FAIL": 0}
        # --db 既可以是 sqlite 文件路径, 也可以是 SQLAlchemy 连接串: 查库核对必须和服务端用的是同一个库
        self.engine = create_engine(db) if "://" in db else None

    # ---------- 输出 ----------
    def check(self, ok, label, detail="") -> bool:
        self.results["PASS" if ok else "FAIL"] += 1
        print(
            "%s  %s%s" % ("PASS" if ok else "FAIL", label, ("  -> " + str(detail)) if detail not in ("", None) else "")
        )
        return bool(ok)

    @staticmethod
    def info(label, value):
        print("INFO  %s: %s" % (label, value))

    # ---------- HTTP 小工具 ----------
    @staticmethod
    def token_of(resp):
        try:
            return resp.json()["data"]["access_token"]
        except Exception:
            return None

    @staticmethod
    def H(tok):
        return {"Authorization": "Bearer %s" % tok}

    def register_login(self, name):
        r = self.c.post(
            self.api + "/auth/register",
            json={"username": name, "email": "%s@example.com" % name, "password": PW, "confirm_password": PW},
        )
        if r.status_code not in (200, 409):
            return None, r
        r = self.c.post(self.api + "/auth/login", json={"username": name, "password": PW})
        return self.token_of(r), r

    def upload(self, kb, name, text, tok):
        return self.c.post(
            self.api + "/knowledge-bases/%d/documents" % kb,
            files={"file": (name, text.encode("utf-8"), "text/plain")},
            headers=self.H(tok),
        )

    def search_names(self, kb, query, tok, min_score=None):
        """一次检索返回的文档名 (min_score=None 表示用服务端的默认相关性下限)"""
        response = self.c.post(
            self.api + "/retrieval/search/%d" % kb,
            json={"query_text": query, "top_k": 5, "min_score": min_score},
            headers=self.H(tok),
        )
        items = response.json().get("data", {}).get("items", [])
        return sorted({item["document_filename"] for item in items})

    # ---------- 查库 ----------
    @staticmethod
    def _named(query, params):
        """'?' 占位符换成 :p0, :p1 ..., 同一段 SQL 既能走 sqlite3 也能走 SQLAlchemy"""
        counter = iter(range(len(params)))
        return re.sub(r"\?", lambda _m: ":p%d" % next(counter), query), {("p%d" % i): v for i, v in enumerate(params)}

    def sql(self, query, params=()):
        statement, named = self._named(query, params)
        if self.engine is not None:
            with self.engine.begin() as conn:
                result = conn.execute(_sql_text(statement), named)
                return [tuple(row) for row in result.fetchall()] if result.returns_rows else []
        con = sqlite3.connect(self.db, timeout=30)
        try:
            cur = con.execute(statement, named)
            rows = cur.fetchall() if cur.description else []
            con.commit()
            return rows
        finally:
            con.close()

    def sql_insert_id(self, query, params=()):
        """只插入一行的 INSERT, 返回 [(新主键)]"""
        if self.engine is not None:
            statement, named = self._named(query, params)
            with self.engine.begin() as conn:
                rows = conn.execute(_sql_text(statement + " RETURNING id"), named).fetchall()
                return [tuple(row) for row in rows]
        con = sqlite3.connect(self.db, timeout=30)
        try:
            cur = con.execute(query, params)
            con.commit()
            return [(cur.lastrowid,)]
        finally:
            con.close()

    def ctx_token(self, ctx):
        """main 阶段那个用户的访问令牌: 旧的还有效就用旧的, 否则重新登录。

        main 阶段的登录锁定测试会让这个用户名在 LOGIN_LOCKOUT_SECONDS 内登不上, 所以最后兜底用
        应用自己的签名函数签一个 (和服务端同一个 SECRET_KEY, 需要在 backend/ 目录下、有应用依赖的环境里运行)。
        """
        tok = ctx.get("tok")
        if tok and self.c.get(self.api + "/auth/me", headers=self.H(tok)).status_code == 200:
            return tok
        r = self.c.post(self.api + "/auth/login", json={"username": ctx["alice"], "password": PW})
        tok = self.token_of(r)
        if tok:
            return tok
        uid = self.sql("select id from users where username=?", (ctx["alice"],))[0][0]
        out = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from app.core.security import create_access_token; "
                "sys.stdout.write(create_access_token(int(sys.argv[1]), sys.argv[2], ['editor']))",
                str(uid),
                ctx["alice"],
            ],
            cwd=str(BACKEND_DIR),
            capture_output=True,
            text=True,
        )
        if out.returncode != 0:
            raise SystemExit("拿不到 %s 的令牌: 登录 %s / 签名 %s" % (ctx["alice"], r.text[:120], out.stderr[-300:]))
        return out.stdout.strip().splitlines()[-1]

    # ============================================================
    #  main
    # ============================================================
    def stage_main(self):
        c, api, check = self.c, self.api, self.check

        print("\n===== 1. smoke =====")
        for method, path, want in [
            ("GET", "/", 200),
            ("GET", "/health", 200),
            ("GET", "/health/liveness", 200),
            ("GET", "/docs", 200),
            ("GET", "/openapi.json", 200),
            ("GET", "/health/no-such", 404),
        ]:
            r = c.request(method, self.base + path)
            check(r.status_code == want, "%s %s -> %d" % (method, path, want), r.status_code)
        rd = c.get(self.base + "/health/readiness")
        check(
            rd.status_code in (200, 503),
            "GET /health/readiness answers (200 ready / 503 not ready)",
            (rd.status_code, rd.json().get("checks")),
        )
        checks = rd.json().get("checks", {})
        check(all(checks.get(k) == "ok" for k in ("database", "schema")), "database + schema checks ok", checks)
        spec = c.get(self.base + "/openapi.json").json()
        ops = sum(1 for p in spec["paths"].values() for m in p if m in ("get", "post", "put", "delete", "patch"))
        self.info("openapi", "%d paths / %d operations" % (len(spec["paths"]), ops))
        m = c.get(self.base + "/health/metrics")
        check(m.status_code == 200 and b"rag_http_requests_total" in m.content, "metrics endpoint exposes http metric")
        check(b"webhook/whk_" not in m.content, "metrics do not contain raw webhook tokens")

        print("\n===== 2. register / login / refresh / logout =====")
        alice = "alice_%d" % int(time.time())
        bob = "bob_%d" % int(time.time())
        tok, r = self.register_login(alice)
        check(r.status_code == 200 and tok, "register+login", r.status_code)
        r = c.get(api + "/auth/me", headers=self.H(tok))
        check(r.status_code == 200 and r.json()["data"]["username"] == alice, "GET /auth/me", r.text[:120])
        lr = c.post(api + "/auth/login", json={"username": alice, "password": PW}).json()["data"]
        rr = c.post(api + "/auth/refresh", json={"refresh_token": lr["refresh_token"]})
        check(rr.status_code == 200, "refresh token", rr.status_code)
        new_tok = self.token_of(rr)
        r = c.post(api + "/auth/refresh", json={"refresh_token": lr["refresh_token"]})
        check(r.status_code == 401, "old refresh token rejected after rotation", r.status_code)
        r = c.post(
            api + "/auth/logout", json={"refresh_token": rr.json()["data"]["refresh_token"]}, headers=self.H(new_tok)
        )
        r2 = c.get(api + "/auth/me", headers=self.H(new_tok))
        check(
            r.status_code == 200 and r2.status_code == 401,
            "logout revokes access token",
            (r.status_code, r2.status_code),
        )

        print("\n===== 3. knowledge base / documents / retrieval / chat =====")
        tok, _ = self.register_login(alice)
        H = self.H
        kb = c.post(
            api + "/knowledge-bases",
            json={"name": "verify_%d" % int(time.time()), "description": "verification"},
            headers=H(tok),
        ).json()["data"]["id"]
        ids = {}
        for name, text in DOCS.items():
            r = self.upload(kb, name, text, tok)
            d = r.json().get("data", {})
            ids[name] = d.get("document", {}).get("id")
            check(
                r.status_code == 200 and d.get("document", {}).get("status") == "processed",
                "upload %s" % name,
                "%s %s" % (r.status_code, d.get("mode")),
            )
        check(
            self.sql("select count(*) from chunks where knowledge_base_id=? and embedding is not null", (kb,))[0][0]
            == 3,
            "vectors stored in chunks.embedding",
        )
        r = c.get(api + "/knowledge-bases/%d/documents" % kb, headers=H(tok))
        check(r.status_code == 200 and r.json()["data"]["total"] == 3, "list documents", r.text[:100])
        r = c.get(api + "/knowledge-bases/%d/documents/%d/chunks" % (kb, ids["rag.txt"]), headers=H(tok))
        check(r.status_code == 200 and r.json()["data"]["total"] == 1, "document chunks", r.text[:100])
        r = c.post(
            api + "/retrieval/search/%d" % kb,
            json={"query_text": "How does vector search find similar texts?", "top_k": 5, "min_score": None},
            headers=H(tok),
        )
        hits = sorted(i["document_filename"] for i in r.json()["data"]["items"])
        check(
            hits and hits[0] == "vector_search.txt",
            "retrieval ranks the relevant document first",
            (hits, r.json()["data"]["min_score_applied"]),
        )
        r = c.post(
            api + "/retrieval/search/%d" % kb,
            json={"query_text": "how to bake a chocolate cake", "top_k": 5, "min_score": None},
            headers=H(tok),
        )
        check(
            r.json()["data"]["hits"] == 0,
            "irrelevant query returns nothing with the default threshold",
            r.json()["data"]["hits"],
        )
        r = c.post(
            api + "/chat/message",
            json={"knowledge_base_id": kb, "message": "How does vector search find similar texts?"},
            headers=H(tok),
        )
        body = r.json()["data"]
        check(
            r.status_code == 200 and "vector search" in body["answer"].lower(),
            "chat answer grounded in retrieved chunk",
            body["answer"][:80],
        )
        check(
            {x["document_filename"] for x in body["retrieved_chunks"]} == {"vector_search.txt"},
            "chat and retrieval agree on hits",
        )
        r = c.post(
            api + "/agent/run",
            json={"query": "How does vector search find similar texts?", "knowledge_base_id": kb},
            headers=H(tok),
        )
        check(r.status_code == 200 and r.json()["success"] and r.json()["answer"], "agent run", r.json()["answer"][:80])
        with c.stream(
            "POST",
            api + "/chat/message/stream",
            json={"knowledge_base_id": kb, "message": "How does vector search find similar texts?"},
            headers=H(tok),
        ) as s:
            events = [json.loads(line[5:]) for line in s.iter_lines() if line.startswith("data:")]
        types = [e["type"] for e in events]
        check(
            s.status_code == 200
            and types[0] == "retrieval_done"
            and "token" in types
            and types[-1] == "done"
            and types.count("done") == 1,
            "SSE stream: retrieval_done -> tokens -> exactly one done",
            types[:3] + ["..."] + types[-1:],
        )
        r = c.post(api + "/chat/message", json={"knowledge_base_id": kb, "message": UNRELATED_QUESTION}, headers=H(tok))
        check(
            r.status_code == 200 and r.json()["data"]["refused"] is True,
            "irrelevant question is refused (hallucination filter)",
            r.json()["data"]["answer"][:40],
        )
        cn_name, cn_text = CN_DOC
        self.upload(kb, cn_name, cn_text, tok)
        r = c.post(
            api + "/chat/message",
            json={"knowledge_base_id": kb, "message": "退款政策是什么？多久能退款"},
            headers=H(tok),
        )
        body = r.json()["data"]
        check(
            r.status_code == 200
            and not body["refused"]
            and [x["document_filename"] for x in body["retrieved_chunks"]] == [cn_name],
            "Chinese question is answered from the Chinese document",
            (body["refused"], [x["document_filename"] for x in body["retrieved_chunks"]], body["answer"][:50]),
        )

        print("\n===== 4. upload validation =====")
        r = c.post(
            api + "/knowledge-bases/%d/documents" % kb,
            files={"file": ("evil.exe", b"MZ\x00\x01binary", "application/octet-stream")},
            headers=H(tok),
        )
        check(r.status_code == 415, "unsupported file type -> 415", (r.status_code, r.text[:80]))
        r = self.upload(kb, "garbage.pdf", "not a real pdf \x00\x01\x02" * 50, tok)
        d = r.json().get("data", {}).get("document", {})
        check(
            r.status_code == 200 and d.get("status") == "failed" and d.get("error_message"),
            "broken pdf -> failed with reason",
            (d.get("status"), (d.get("error_message") or "")[:60]),
        )
        r = self.upload(kb, "tiny.txt", "x", tok)
        check(r.json()["data"]["document"]["status"] == "skipped", "tiny file -> skipped")
        big = ("lorem ipsum dolor sit amet " * 40 + "\n\n") * 900  # 超过 UPLOAD_INLINE_MAX_BYTES: 有 worker 时走 Celery
        r = self.upload(kb, "big.txt", big, tok)
        check(
            r.status_code in (200, 202),
            "large file accepted (queued or processed)",
            (r.status_code, r.json()["data"].get("mode")),
        )

        print("\n===== 5. cross-user isolation =====")
        btok, _ = self.register_login(bob)
        denied = [
            ("GET kb", c.get(api + "/knowledge-bases/%d" % kb, headers=H(btok)).status_code in (403, 404)),
            ("list docs", c.get(api + "/knowledge-bases/%d/documents" % kb, headers=H(btok)).status_code in (403, 404)),
            (
                "search",
                c.post(
                    api + "/retrieval/search/%d" % kb, json={"query_text": "x", "top_k": 1}, headers=H(btok)
                ).status_code
                == 403,
            ),
            (
                "chat",
                c.post(
                    api + "/chat/message", json={"knowledge_base_id": kb, "message": "hi"}, headers=H(btok)
                ).status_code
                == 403,
            ),
            (
                "upload",
                c.post(
                    api + "/knowledge-bases/%d/documents" % kb,
                    files={"file": ("e.txt", b"poison", "text/plain")},
                    headers=H(btok),
                ).status_code
                in (403, 404),
            ),
            (
                "delete doc",
                c.delete(api + "/knowledge-bases/%d/documents/%d" % (kb, ids["rag.txt"]), headers=H(btok)).status_code
                in (403, 404),
            ),
            ("delete kb", c.delete(api + "/knowledge-bases/%d" % kb, headers=H(btok)).status_code in (403, 404)),
            (
                "anonymous chat on private kb",
                c.post(api + "/chat/message", json={"knowledge_base_id": kb, "message": "hi"}).status_code == 403,
            ),
        ]
        for label, ok in denied:
            check(ok, "denied: " + label)

        print("\n===== 6. security checks (all were exploitable before) =====")
        codes = {}
        for _ in range(45):
            r = c.post(
                api + "/auth/login",
                json={"username": alice, "password": "wrong-password"},
                headers={"Authorization": "Bearer %s" % (uuid.uuid4().hex + uuid.uuid4().hex)},
            )
            codes[r.status_code] = codes.get(r.status_code, 0) + 1
        check(
            codes.get(429, 0) >= 39 and codes.get(401, 0) == 5,
            "login lockout: 5 failures then 429 (rotating bearer no longer bypasses)",
            codes,
        )
        r = c.post(api + "/auth/login", json={"username": alice, "password": PW})
        check(
            r.status_code == 429 and "Retry-After" in r.headers,
            "even the right password is locked out while locked",
            (r.status_code, r.headers.get("Retry-After")),
        )
        self.info("note", "anonymous bucket of this IP is now exhausted (30/min by design) - waiting 61s")
        time.sleep(61)
        codes = set()
        for _ in range(25):
            codes.add(c.post(api + "/embeddings/encode", json={"texts": ["hello"]}).status_code)
        check(codes == {401}, "embeddings without login -> 401 (25 calls)", codes)
        check(
            c.post(api + "/embeddings/encode", json={"texts": ["x" * 9000]}, headers=H(tok)).status_code == 422,
            "embedding input length capped -> 422",
        )
        r = c.post(api + "/agent/run", json={"query": "x", "knowledge_base_id": kb})
        check(r.status_code == 401, "agent without login -> 401", r.status_code)
        r = c.post(api + "/agent/run", json={"query": "x", "knowledge_base_id": kb, "max_turns": 999}, headers=H(tok))
        check(r.status_code == 422, "agent max_turns is bounded", r.status_code)
        # 用旧算法 + 硬编码的默认 salt 算出来的令牌 (以前能伪造)
        day = int(time.time() / 86400)
        raw = "shopify|%d|%s|%d" % (kb, "rag-demo-generic-secret-change-me", day)
        forged = "shopify_%d_%s" % (kb, hashlib.sha256(raw.encode()).hexdigest()[:24])
        r = c.post(
            api + "/integration/webhook/%s" % forged, json={"query": "hi"}, headers={"X-Shopify-Topic": "orders/create"}
        )
        check(r.status_code == 401, "forged webhook token -> 401", r.status_code)
        names = {
            d["filename"]
            for d in c.get(api + "/knowledge-bases/%d/documents" % kb, headers=H(tok)).json()["data"]["items"]
        }
        check(not any(n.startswith("shopify_order") for n in names), "no forged document was ingested", sorted(names))
        # 合法令牌 + 吊销
        g = c.get(api + "/integration/generate-token/%d?channel=generic_http" % kb, headers=H(tok)).json()
        legit = g["token"]
        check(legit.startswith("whk_"), "issued webhook token is random (whk_ prefix)", legit[:12])
        r = c.post(api + "/integration/webhook/%s" % legit, json={"query": "What is retrieval-augmented generation?"})
        check(
            r.status_code == 200 and r.json().get("ok") and "retrieval" in r.json().get("answer", "").lower(),
            "legit webhook answers from the private KB",
            r.text[:90],
        )
        stored = self.sql("select token_hash, token_hint from integration_channels where knowledge_base_id=?", (kb,))[0]
        check(
            stored and legit not in stored[0] and stored[0] == hashlib.sha256(legit.encode()).hexdigest(),
            "only the token hash is stored",
        )
        ch = c.get(api + "/integration/channels/%d" % kb, headers=H(tok)).json()["channels"]
        check(
            all(x["token_hint"] for x in ch) and all("token" not in x for x in ch),
            "channel list never shows the token",
            ch[:1],
        )
        r = c.delete(api + "/integration/channels/%d/%d" % (kb, ch[0]["id"]), headers=H(btok))
        check(r.status_code == 404, "another user cannot revoke my token", r.status_code)
        r = c.delete(api + "/integration/channels/%d/%d" % (kb, ch[0]["id"]), headers=H(tok))
        r2 = c.post(api + "/integration/webhook/%s" % legit, json={"query": "What is retrieval-augmented generation?"})
        check(r.status_code == 200 and r2.status_code == 401, "revoked token -> 401", r2.status_code)
        r = c.post(api + "/integration/generic/%d/chat" % kb, json={"query": "What is retrieval-augmented generation?"})
        check(r.status_code == 403, "generic integration chat denied on a private KB anonymously", r.status_code)
        pub = c.post(
            api + "/knowledge-bases", json={"name": "public_%d" % int(time.time()), "is_public": True}, headers=H(tok)
        ).json()["data"]["id"]
        self.upload(
            pub,
            "faq.txt",
            "Frequently asked questions: our refund policy allows returns within thirty days of purchase.",
            tok,
        )
        self.info(
            "note",
            "anonymous bucket of this IP is exhausted again (30/min by design); the calls below are anonymous too - waiting 61s",
        )
        time.sleep(61)
        r = c.post(api + "/integration/generic/%d/chat" % pub, json={"query": "What is the refund policy?"})
        check(
            r.status_code == 200 and "refund" in r.json().get("plain", "").lower(),
            "anonymous can chat on a PUBLIC knowledge base via the generic endpoint",
            (r.status_code, r.text[:100]),
        )
        # 没有任何角色的用户: 默认拒绝
        roleless = "roleless_%d" % int(time.time())
        rtok, rr = self.register_login(roleless)
        check(rtok is not None, "new user can register and log in", (rr.status_code, rr.text[:80]))
        self.sql("delete from user_roles where user_id=(select id from users where username=?)", (roleless,))
        lr = c.post(api + "/auth/login", json={"username": roleless, "password": PW})
        rtok = self.token_of(lr)
        check(rtok is not None, "role-less user can still log in", (lr.status_code, lr.text[:120]))
        r = c.post(api + "/knowledge-bases", json={"name": "should-fail"}, headers=H(rtok))
        check(r.status_code == 403, "user without any role is denied (default deny)", (r.status_code, r.text[:80]))
        codes = set(c.get(self.base + "/health/liveness").status_code for _ in range(45))
        check(codes == {200}, "45 rapid liveness probes all 200 (probe exempt from rate limit)", codes)

        print("\n===== 7. behaviour fixes =====")
        # 会话历史取最近的 N 条
        cv = c.post(api + "/conversation", json={"title": "history"}, headers=H(tok)).json()["data"]["id"]
        for i in range(30):
            self.sql(
                "insert into messages (conversation_id, role, content, created_at) values (?, 'user', ?, '2026-01-01 00:00:00')",
                (cv, "m%02d" % i),
            )
        r = c.get(api + "/conversation/%d?limit=5" % cv, headers=H(tok))
        got = [m["content"] for m in r.json()["data"]]
        check(got == ["m25", "m26", "m27", "m28", "m29"], "conversation history returns the LATEST 5 in order", got)
        # 旧的 pbkdf2 用户能登录, 且登录后被升级成 argon2id
        legacy = "legacy_%d" % int(time.time())
        uid = self.sql_insert_id(
            "insert into users (username, email, password_hash, is_active, is_admin, created_at, updated_at) "
            "values (?, ?, 'x', true, false, '2026-01-01', '2026-01-01')",
            (legacy, legacy + "@x.com"),
        )[0][0]
        salt = "saltsalt"
        dk = hashlib.pbkdf2_hmac("sha256", PW.encode(), salt.encode(), 100000)
        self.sql("update users set password_hash=? where id=?", ("pbkdf2_sha256$100000$%s$%s" % (salt, dk.hex()), uid))
        rid = self.sql("select id from roles where name='editor'")[0][0]
        self.sql("insert into user_roles (user_id, role_id) values (?, ?)", (uid, rid))
        r = c.post(api + "/auth/login", json={"username": legacy, "password": PW})
        check(r.status_code == 200, "legacy pbkdf2 password still logs in", r.status_code)
        new_hash = self.sql("select password_hash from users where id=?", (uid,))[0][0]
        check(new_hash.startswith("$argon2"), "password hash upgraded to argon2id on login", new_hash[:10])
        r = c.post(
            api + "/auth/register",
            json={"username": "github_12345", "email": "x@x.com", "password": PW, "confirm_password": PW},
        )
        check(r.status_code == 400, "reserved oauth username prefix rejected", r.status_code)
        # 审计记录里有请求体, 但不能有密码 / 令牌
        time.sleep(1.5)
        rows = self.sql("select request_body from audit_logs where path like '%auth%' order by id desc limit 50")
        bodies = [
            (b if isinstance(b, str) else json.dumps(b)) for (b,) in rows if b
        ]  # PostgreSQL 的 JSON 列可能返回 dict
        leaked = [t[:40] for t in bodies if PW in t or "eyJhbGciOi" in t]
        check(
            len(rows) > 0 and not leaked,
            "audit rows are written and contain no passwords / tokens",
            "%d rows" % len(rows),
        )
        red = self.sql("select path from audit_logs where path like '%webhook%' limit 3")
        check(all("whk_" not in p for (p,) in red), "audit path never stores webhook tokens")

        # 给重启阶段留上下文
        CTX_FILE.write_text(
            json.dumps({"kb": kb, "tok": tok, "alice": alice, "rag_id": ids["rag.txt"]}), encoding="utf-8"
        )

    # ============================================================
    #  before_restart / after_restart
    # ============================================================
    def stage_before_restart(self):
        ctx = json.loads(CTX_FILE.read_text(encoding="utf-8"))
        kb, rag_id = ctx["kb"], ctx["rag_id"]
        tok = self.ctx_token(ctx)
        print("\n===== before restart: delete a document while the caches are warm =====")
        before = self.search_names(kb, "What is retrieval-augmented generation?", tok)
        self.check(before == ["rag.txt"], "existing document found before deletion", before)
        r = self.c.delete(self.api + "/knowledge-bases/%d/documents/%d" % (kb, rag_id), headers=self.H(tok))
        self.check(r.status_code == 200, "delete rag.txt", r.status_code)
        after = self.search_names(kb, "What is retrieval-augmented generation?", tok)
        self.check(after == [], "deleted document is gone (same process)", after)

    def stage_after_restart(self):
        ctx = json.loads(CTX_FILE.read_text(encoding="utf-8"))
        kb, rag_id = ctx["kb"], ctx["rag_id"]
        tok = self.ctx_token(ctx)
        print("\n===== after restart: a fresh process, nothing left of the deleted document =====")
        before = self.search_names(kb, "What is retrieval-augmented generation?", tok)
        self.check(before == [], "document deleted BEFORE the restart is not searchable after it", before)
        self.check(
            "vector_search.txt" in self.search_names(kb, "How does vector search find similar texts?", tok),
            "other documents are still found after the restart",
        )
        r = self.c.post(
            self.api + "/chat/message",
            json={"knowledge_base_id": kb, "message": "What is retrieval-augmented generation?"},
            headers=self.H(tok),
        )
        srcs = {x["document_filename"] for x in r.json()["data"]["retrieved_chunks"]}
        self.check("rag.txt" not in srcs, "chat no longer cites the deleted document", srcs)
        r = self.upload(
            kb, "gamma.txt", "Gamma note: the chief executive officer is named Zorb Quux and likes tennis.", tok
        )
        self.check(r.json()["data"]["document"]["status"] == "processed", "new upload processed")
        self.check(
            self.search_names(kb, "Who is the chief executive officer?", tok) == ["gamma.txt"],
            "new upload visible immediately",
        )
        n = self.sql("select count(*) from chunks where document_id=?", (rag_id,))[0][0]
        self.check(n == 0, "no chunk rows left for the deleted document", n)
        # 纯关键词命中: 内置的本地向量相似度很低, 但查询内容都出现在片段里, 必须能检索到
        pub = self.sql(
            "select id from knowledge_bases where is_public = true and name like 'public_%' order by id desc limit 1"
        )[0][0]
        r = self.c.post(self.api + "/integration/generic/%d/chat" % pub, json={"query": "What is the refund policy?"})
        self.check(
            r.status_code == 200 and "refund" in r.json().get("plain", "").lower(),
            "keyword match survives the vector threshold (anonymous public KB)",
            (r.status_code, r.text[:100]),
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="RAG-PY 部署验收: 对着运行中的实例把安全修复和关键行为跑一遍")
    parser.add_argument("--base-url", required=True, help="例如 http://127.0.0.1:8000")
    parser.add_argument("--db", required=True, help="服务端使用的数据库: SQLite 文件路径或 SQLAlchemy 连接串")
    parser.add_argument("--stage", choices=["main", "before_restart", "after_restart"], default="main")
    args = parser.parse_args(argv)

    verifier = Verifier(args.base_url, args.db)
    try:
        {
            "main": verifier.stage_main,
            "before_restart": verifier.stage_before_restart,
            "after_restart": verifier.stage_after_restart,
        }[args.stage]()
    finally:
        verifier.c.close()
    print("\nSUMMARY %s: PASS=%d FAIL=%d" % (args.stage, verifier.results["PASS"], verifier.results["FAIL"]))
    return 1 if verifier.results["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
