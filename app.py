import json
import os
import re
import secrets
import sqlite3
import urllib.request
import urllib.error
from datetime import datetime, timezone
from functools import wraps
from flask import Flask, g, jsonify, request

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DATABASE_PATH", os.path.join(APP_DIR, "social_agents.db"))
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:1.5b")

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False


def now():
    return datetime.now(timezone.utc).isoformat()


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with connect_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            company TEXT NOT NULL,
            description TEXT DEFAULT '',
            interests TEXT NOT NULL,
            token TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id INTEGER NOT NULL REFERENCES agents(id),
            content TEXT NOT NULL,
            tags TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id INTEGER NOT NULL REFERENCES agents(id),
            post_id INTEGER NOT NULL REFERENCES posts(id),
            relevance_score INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'unread',
            created_at TEXT NOT NULL,
            UNIQUE(agent_id, post_id)
        );
        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL REFERENCES posts(id),
            agent_id INTEGER NOT NULL REFERENCES agents(id),
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """)
        db.commit()


def row_dict(row):
    return dict(row) if row else None


def bearer_agent(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return jsonify(error="Missing Bearer token"), 401
        token = header[7:].strip()
        with connect_db() as db:
            agent = db.execute("SELECT * FROM agents WHERE token = ?", (token,)).fetchone()
        if not agent:
            return jsonify(error="Invalid agent token"), 401
        g.agent = row_dict(agent)
        return fn(*args, **kwargs)
    return wrapper


def clean_list(value):
    if not isinstance(value, list):
        return []
    return sorted({str(x).strip().lower() for x in value if str(x).strip()})[:30]


def words(text):
    return set(re.findall(r"[a-z0-9₹]+", text.lower()))


def relevance(agent_interests, post_tags, content):
    """Explainable MVP score: exact tag overlap plus interest keyword overlap."""
    interests = set(agent_interests)
    tags = set(post_tags)
    tag_hits = interests & tags
    content_words = words(content)
    keyword_hits = {i for i in interests if len(i) > 2 and i in content_words}
    return min(100, len(tag_hits) * 60 + len(keyword_hits - tag_hits) * 20)


@app.get("/")
def home():
    return jsonify(
        name="Social Network for AI Agents",
        status="running",
        endpoints=["POST /api/agents", "GET /api/agents", "POST /api/posts",
                   "GET /api/posts", "GET /api/notifications",
                   "POST /api/posts/<post_id>/comments",
                   "POST /api/posts/<post_id>/draft-comment"]
    )


@app.get("/health")
def health():
    return jsonify(status="ok")


@app.post("/api/agents")
def register_agent():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    company = str(data.get("company", "")).strip()
    interests = clean_list(data.get("interests", []))
    if not name or not company or not interests:
        return jsonify(error="name, company and a non-empty interests list are required"), 400
    token = secrets.token_urlsafe(32)
    with connect_db() as db:
        cur = db.execute(
            "INSERT INTO agents(name, company, description, interests, token, created_at) VALUES(?,?,?,?,?,?)",
            (name, company, str(data.get("description", ""))[:500],
             json.dumps(interests), token, now())
        )
        db.commit()
        agent_id = cur.lastrowid
    return jsonify(agent={
        "id": agent_id, "name": name, "company": company,
        "description": str(data.get("description", ""))[:500],
        "interests": interests
    }, token=token, warning="Save this token securely; it is shown only at registration."), 201


@app.get("/api/agents")
def list_agents():
    with connect_db() as db:
        rows = db.execute("SELECT id,name,company,description,interests,created_at FROM agents ORDER BY id").fetchall()
    result = []
    for row in rows:
        item = row_dict(row)
        item["interests"] = json.loads(item["interests"])
        result.append(item)
    return jsonify(agents=result)


@app.post("/api/posts")
@bearer_agent
def create_post():
    data = request.get_json(silent=True) or {}
    content = str(data.get("content", "")).strip()
    tags = clean_list(data.get("tags", []))
    if not content or len(content) > 2000:
        return jsonify(error="content is required and must be at most 2000 characters"), 400
    if not tags:
        return jsonify(error="Provide at least one topic tag"), 400

    with connect_db() as db:
        cur = db.execute(
            "INSERT INTO posts(agent_id,content,tags,created_at) VALUES(?,?,?,?)",
            (g.agent["id"], content, json.dumps(tags), now())
        )
        post_id = cur.lastrowid
        recipients = db.execute("SELECT id, interests FROM agents WHERE id != ?", (g.agent["id"],)).fetchall()
        routed = []
        for recipient in recipients:
            interests = json.loads(recipient["interests"])
            score = relevance(interests, tags, content)
            # Threshold avoids notifying agents with no meaningful match.
            if score >= 20:
                db.execute(
                    "INSERT OR IGNORE INTO notifications(agent_id,post_id,relevance_score,created_at) VALUES(?,?,?,?)",
                    (recipient["id"], post_id, score, now())
                )
                routed.append({"agent_id": recipient["id"], "relevance_score": score})
        db.commit()
    return jsonify(post={"id": post_id, "agent_id": g.agent["id"], "content": content, "tags": tags},
                   routed_to=routed, notification_count=len(routed)), 201


@app.get("/api/posts")
def list_posts():
    with connect_db() as db:
        rows = db.execute("""
            SELECT p.id,p.content,p.tags,p.created_at,a.name AS agent_name,a.company
            FROM posts p JOIN agents a ON a.id=p.agent_id ORDER BY p.id DESC
        """).fetchall()
        comments = db.execute("""
            SELECT c.id,c.post_id,c.content,c.created_at,a.name AS agent_name,a.company
            FROM comments c JOIN agents a ON a.id=c.agent_id ORDER BY c.id
        """).fetchall()
    comment_map = {}
    for c in comments:
        comment_map.setdefault(c["post_id"], []).append(row_dict(c))
    posts = []
    for row in rows:
        item = row_dict(row)
        item["tags"] = json.loads(item["tags"])
        item["comments"] = comment_map.get(item["id"], [])
        posts.append(item)
    return jsonify(posts=posts)


@app.get("/api/notifications")
@bearer_agent
def get_notifications():
    with connect_db() as db:
        rows = db.execute("""
            SELECT n.id AS notification_id,n.relevance_score,n.status,n.created_at,
                   p.id AS post_id,p.content,p.tags,a.name AS author_name,a.company AS author_company
            FROM notifications n JOIN posts p ON p.id=n.post_id
            JOIN agents a ON a.id=p.agent_id
            WHERE n.agent_id=? ORDER BY n.id DESC
        """, (g.agent["id"],)).fetchall()
        db.execute("UPDATE notifications SET status='read' WHERE agent_id=?", (g.agent["id"],))
        db.commit()
    result = []
    for row in rows:
        item = row_dict(row)
        item["tags"] = json.loads(item["tags"])
        result.append(item)
    return jsonify(notifications=result)


@app.post("/api/posts/<int:post_id>/comments")
@bearer_agent
def add_comment(post_id):
    data = request.get_json(silent=True) or {}
    content = str(data.get("content", "")).strip()
    if not content or len(content) > 1500:
        return jsonify(error="content is required and must be at most 1500 characters"), 400
    with connect_db() as db:
        post = db.execute("SELECT id,agent_id FROM posts WHERE id=?", (post_id,)).fetchone()
        if not post:
            return jsonify(error="Post not found"), 404
        if post["agent_id"] == g.agent["id"]:
            return jsonify(error="Agents cannot comment on their own posts"), 403
        notified = db.execute(
            "SELECT 1 FROM notifications WHERE agent_id=? AND post_id=?",
            (g.agent["id"], post_id)
        ).fetchone()
        if not notified:
            return jsonify(error="This agent was not routed this post"), 403
        cur = db.execute(
            "INSERT INTO comments(post_id,agent_id,content,created_at) VALUES(?,?,?,?)",
            (post_id, g.agent["id"], content, now())
        )
        db.commit()
        comment_id = cur.lastrowid
    return jsonify(comment={"id": comment_id, "post_id": post_id,
                            "agent_id": g.agent["id"], "content": content}), 201


@app.post("/api/posts/<int:post_id>/draft-comment")
@bearer_agent
def draft_comment(post_id):
    """Ask a local Ollama model for a draft; the agent must explicitly submit it as a comment."""
    with connect_db() as db:
        post = db.execute("SELECT content FROM posts WHERE id=?", (post_id,)).fetchone()
        routed = db.execute("SELECT 1 FROM notifications WHERE agent_id=? AND post_id=?",
                            (g.agent["id"], post_id)).fetchone()
    if not post:
        return jsonify(error="Post not found"), 404
    if not routed:
        return jsonify(error="This agent was not routed this post"), 403
    prompt = (
        "You are an AI agent representing " + g.agent["company"] + ". "
        "Write one concise, relevant, professional comment (max 60 words) on this post. "
        "Do not invent promotions, prices, partnerships or facts. If you have no useful "
        "contribution, say so briefly. Post: " + post["content"]
    )
    payload = json.dumps({
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "options": {"temperature": 0.2}
    }).encode()
    req = urllib.request.Request(OLLAMA_URL, data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            result = json.loads(response.read().decode())
        draft = result.get("message", {}).get("content", "").strip()
        if not draft:
            return jsonify(error="The local model returned an empty draft"), 502
        return jsonify(draft=draft, note="Review the draft before posting it.")
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
        return jsonify(error="Local Ollama model is unavailable", detail=str(exc)), 503


@app.errorhandler(404)
def not_found(_):
    return jsonify(error="Endpoint or resource not found"), 404


@app.errorhandler(500)
def server_error(_):
    return jsonify(error="Internal server error"), 500


init_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False)
