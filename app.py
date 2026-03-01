import os
import json
import time
import uuid
import sqlite3
import hashlib
import traceback
from datetime import datetime, timedelta
from functools import wraps
from flask import (Flask, render_template, request, jsonify, session,
                   redirect, url_for, g, make_response)

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'coauthor-dev-secret-2024-change-in-prod')
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')
DB_PATH = os.environ.get('DB_PATH', 'coauthor.db')

# Cost config (per 1M tokens, paid tier)
INPUT_COST_PER_M = 0.30
OUTPUT_COST_PER_M = 2.50

# Max output tokens for Gemini
MAX_OUTPUT_TOKENS = 8192

# ─── DB helpers ──────────────────────────────────────────────────────────────

def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
    return g.db

@app.teardown_appcontext
def close_db(e=None):
    db = g.pop('db', None)
    if db: db.close()

def init_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT DEFAULT 'user',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_login TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT DEFAULT 'Untitled Document',
            content TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS document_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            document_id INTEGER NOT NULL,
            content TEXT,
            title TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (document_id) REFERENCES documents(id)
        );
        CREATE TABLE IF NOT EXISTS ui_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            event_name TEXT,
            page TEXT,
            metadata TEXT,
            session_id TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS api_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            endpoint_name TEXT,
            latency_seconds REAL,
            tokens_used INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            estimated_cost REAL,
            status TEXT,
            error_message TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS user_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            session_id TEXT,
            login_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            logout_time TIMESTAMP,
            duration_seconds INTEGER,
            ip_address TEXT,
            user_agent TEXT
        );
        CREATE TABLE IF NOT EXISTS error_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            error_message TEXT,
            stack_trace TEXT,
            endpoint TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    ''')
    # Create admin user
    admin_pw = hash_password('admin123')
    try:
        db.execute("INSERT INTO users (name,email,password_hash,role) VALUES (?,?,?,?)",
                   ('Admin', 'admin@coauthor.ai', admin_pw, 'admin'))
        db.commit()
    except:
        db.rollback()
    db.close()

def hash_password(pw):
    return hashlib.sha256(pw.encode()).hexdigest()

# ─── Auth helpers ─────────────────────────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        db = get_db()
        user = db.execute("SELECT role FROM users WHERE id=?", (session['user_id'],)).fetchone()
        if not user or user['role'] != 'admin':
            return redirect(url_for('editor'))
        return f(*args, **kwargs)
    return decorated

def current_user():
    if 'user_id' not in session:
        return None
    return get_db().execute("SELECT * FROM users WHERE id=?", (session['user_id'],)).fetchone()

# ─── AI wrapper ───────────────────────────────────────────────────────────────

def call_ai_with_metrics(prompt, user_id=None, endpoint='chat'):
    start = time.time()
    db = sqlite3.connect(DB_PATH)
    tokens_used = input_tokens = output_tokens = 0
    status = 'success'
    error_msg = None
    result = None

    try:
        import urllib.request
        import urllib.error

        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
        payload = json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS}
        }).encode()

        req = urllib.request.Request(url, data=payload,
                                     headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())

        result = data['candidates'][0]['content']['parts'][0]['text']
        usage = data.get('usageMetadata', {})
        input_tokens = usage.get('promptTokenCount', len(prompt.split()) * 1)
        output_tokens = usage.get('candidatesTokenCount', len(result.split()) * 1)
        tokens_used = input_tokens + output_tokens

    except Exception as e:
        status = 'error'
        error_msg = str(e)
        result = f"AI service error: {str(e)}"

    latency = time.time() - start
    cost = (input_tokens / 1_000_000 * INPUT_COST_PER_M) + (output_tokens / 1_000_000 * OUTPUT_COST_PER_M)

    try:
        db.execute("""INSERT INTO api_metrics
            (user_id,endpoint_name,latency_seconds,tokens_used,input_tokens,output_tokens,estimated_cost,status,error_message)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (user_id, endpoint, latency, tokens_used, input_tokens, output_tokens, cost, status, error_msg))
        db.commit()
    except:
        pass
    db.close()

    return result, latency, tokens_used, cost, status

def log_error(error_msg, stack, endpoint, user_id=None):
    try:
        db = sqlite3.connect(DB_PATH)
        db.execute("INSERT INTO error_logs (user_id,error_message,stack_trace,endpoint) VALUES (?,?,?,?)",
                   (user_id, error_msg, stack, endpoint))
        db.commit()
        db.close()
    except:
        pass

# ─── Routes: Auth ─────────────────────────────────────────────────────────────

@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('editor'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user and user['password_hash'] == hash_password(password):
            session.permanent = True  # Use PERMANENT_SESSION_LIFETIME (30 days)
            session['user_id'] = user['id']
            session['user_name'] = user['name']
            session['user_role'] = user['role']
            session['session_id'] = str(uuid.uuid4())
            # log session
            db.execute("""INSERT INTO user_sessions (user_id,session_id,ip_address,user_agent)
                          VALUES (?,?,?,?)""",
                       (user['id'], session['session_id'],
                        request.remote_addr, request.user_agent.string[:200]))
            db.execute("UPDATE users SET last_login=CURRENT_TIMESTAMP WHERE id=?", (user['id'],))
            db.commit()
            return redirect(url_for('admin_dashboard') if user['role'] == 'admin' else url_for('editor'))
        return render_template('login.html', error='Invalid email or password')
    return render_template('login.html')

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        if not name or not email or not password:
            return render_template('signup.html', error='All fields required')
        db = get_db()
        existing = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if existing:
            return render_template('signup.html', error='Email already registered')
        db.execute("INSERT INTO users (name,email,password_hash) VALUES (?,?,?)",
                   (name, email, hash_password(password)))
        db.commit()
        return redirect(url_for('login', success='1'))
    return render_template('signup.html')

@app.route('/logout')
def logout():
    if 'user_id' in session and 'session_id' in session:
        db = get_db()
        sess = db.execute("SELECT * FROM user_sessions WHERE session_id=?",
                          (session['session_id'],)).fetchone()
        if sess:
            login_time = datetime.fromisoformat(sess['login_time'])
            duration = int((datetime.utcnow() - login_time).total_seconds())
            db.execute("UPDATE user_sessions SET logout_time=CURRENT_TIMESTAMP, duration_seconds=? WHERE session_id=?",
                       (duration, session['session_id']))
            db.commit()
    session.clear()
    return redirect(url_for('login'))

# ─── Routes: Editor ───────────────────────────────────────────────────────────

@app.route('/editor')
@login_required
def editor():
    db = get_db()
    docs = db.execute("SELECT * FROM documents WHERE user_id=? ORDER BY updated_at DESC",
                      (session['user_id'],)).fetchall()
    return render_template('editor.html', documents=docs, user=current_user())

@app.route('/editor/<int:doc_id>')
@login_required
def editor_doc(doc_id):
    db = get_db()
    doc = db.execute("SELECT * FROM documents WHERE id=? AND user_id=?",
                     (doc_id, session['user_id'])).fetchone()
    if not doc:
        return redirect(url_for('editor'))
    docs = db.execute("SELECT * FROM documents WHERE user_id=? ORDER BY updated_at DESC",
                      (session['user_id'],)).fetchall()
    return render_template('editor.html', documents=docs, current_doc=doc, user=current_user())

# ─── Routes: Documents API ────────────────────────────────────────────────────

@app.route('/api/documents', methods=['POST'])
@login_required
def create_document():
    db = get_db()
    cur = db.execute("INSERT INTO documents (user_id,title,content) VALUES (?,?,?)",
                     (session['user_id'], 'Untitled Document', ''))
    db.commit()
    doc = db.execute("SELECT * FROM documents WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify({'id': doc['id'], 'title': doc['title'], 'content': doc['content']})

@app.route('/api/documents/<int:doc_id>', methods=['GET'])
@login_required
def get_document(doc_id):
    db = get_db()
    doc = db.execute("SELECT * FROM documents WHERE id=? AND user_id=?",
                     (doc_id, session['user_id'])).fetchone()
    if not doc:
        return jsonify({'error': 'Not found'}), 404
    return jsonify(dict(doc))

@app.route('/api/documents/<int:doc_id>', methods=['PUT'])
@login_required
def save_document(doc_id):
    data = request.get_json()
    db = get_db()
    doc = db.execute("SELECT * FROM documents WHERE id=? AND user_id=?",
                     (doc_id, session['user_id'])).fetchone()
    if not doc:
        return jsonify({'error': 'Not found'}), 404
    # Save version
    db.execute("INSERT INTO document_versions (document_id,content,title) VALUES (?,?,?)",
               (doc_id, doc['content'], doc['title']))
    db.execute("UPDATE documents SET title=?,content=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
               (data.get('title', doc['title']), data.get('content', doc['content']), doc_id))
    db.commit()
    return jsonify({'status': 'saved', 'updated_at': datetime.utcnow().isoformat()})

@app.route('/api/documents/<int:doc_id>', methods=['DELETE'])
@login_required
def delete_document(doc_id):
    db = get_db()
    db.execute("DELETE FROM documents WHERE id=? AND user_id=?", (doc_id, session['user_id']))
    db.commit()
    return jsonify({'status': 'deleted'})

@app.route('/api/documents/<int:doc_id>/versions', methods=['GET'])
@login_required
def get_versions(doc_id):
    db = get_db()
    doc = db.execute("SELECT * FROM documents WHERE id=? AND user_id=?",
                     (doc_id, session['user_id'])).fetchone()
    if not doc:
        return jsonify({'error': 'Not found'}), 404
    versions = db.execute("SELECT * FROM document_versions WHERE document_id=? ORDER BY created_at DESC LIMIT 20",
                          (doc_id,)).fetchall()
    return jsonify([dict(v) for v in versions])

# ─── Routes: AI ───────────────────────────────────────────────────────────────

@app.route('/api/ai/chat', methods=['POST'])
@login_required
def ai_chat():
    data = request.get_json()
    user_message = data.get('message', '')
    doc_content = data.get('document_content', '')
    selected_text = data.get('selected_text', '')
    action = data.get('action', '')

    context_parts = []
    if doc_content:
        context_parts.append(f"DOCUMENT CONTENT:\n{doc_content[:3000]}")
    if selected_text:
        context_parts.append(f"SELECTED TEXT:\n{selected_text}")

    context = "\n\n".join(context_parts)

    if action:
        action_prompts = {
            'tone_check': f"Analyze the tone and writing style of this text. Be specific and concise:\n\n{doc_content[:2000]}",
            'fix_grammar': f"Fix grammar and improve clarity. Return ONLY the corrected text, nothing else:\n\n{selected_text or doc_content[:2000]}",
            'summarize': f"Provide a concise 2-3 sentence summary:\n\n{selected_text or doc_content[:2000]}",
            'improve': f"Improve this text for clarity, flow and impact. Return ONLY the improved version:\n\n{selected_text or doc_content[:2000]}",
            'make_professional': f"Rewrite this in a professional, polished tone. Return ONLY the rewritten text:\n\n{selected_text or doc_content[:2000]}",
            'simplify': f"Simplify this text for a general audience. Return ONLY the simplified version:\n\n{selected_text or doc_content[:2000]}",
            'expand': f"Expand this text with more detail and examples. Return ONLY the expanded version:\n\n{selected_text or doc_content[:1000]}",
        }
        prompt = action_prompts.get(action, user_message)
    else:
        system = """You are Co-Author Intelligence, an expert AI writing assistant embedded in a document editor.
You have full context of the user's document. Be helpful, specific, and concise.
When proposing edits, always return them clearly marked so they can be applied with one click.
If providing a rewritten version, wrap it in <PROPOSED_EDIT> tags.
Format your responses in clean markdown."""
        
        prompt = f"{system}\n\n{context}\n\nUSER REQUEST: {user_message}"

    result, latency, tokens, cost, status = call_ai_with_metrics(
        prompt, session['user_id'], action or 'chat'
    )

    # If the call failed (error status), never treat response as an editable proposal
    is_error = (status == 'error')

    # detect proposed edits — only when there's no error
    has_edit = False
    edit_content = ''
    if not is_error:
        if '<PROPOSED_EDIT>' in result:
            import re
            m = re.search(r'<PROPOSED_EDIT>(.*?)</PROPOSED_EDIT>', result, re.DOTALL)
            if m:
                has_edit = True
                edit_content = m.group(1).strip()
                result = result.replace(f'<PROPOSED_EDIT>{m.group(1)}</PROPOSED_EDIT>', '').strip()
        elif action in ('fix_grammar', 'improve', 'make_professional', 'simplify', 'expand') and result:
            has_edit = True
            edit_content = result

    # Get cumulative token usage for this user
    db = get_db()
    user_token_stats = db.execute(
        """SELECT COALESCE(SUM(tokens_used),0) as total_tokens,
                  COALESCE(SUM(estimated_cost),0) as total_cost,
                  COUNT(*) as total_requests
           FROM api_metrics WHERE user_id=?""",
        (session['user_id'],)
    ).fetchone()

    return jsonify({
        'response': result,
        'has_edit': has_edit,
        'edit_content': edit_content,
        'action': action,
        'is_error': is_error,
        'latency': round(latency, 2),
        'tokens': tokens,
        'cost': round(cost, 6),
        'user_total_tokens': int(user_token_stats['total_tokens']),
        'user_total_cost': round(float(user_token_stats['total_cost']), 6),
        'user_total_requests': int(user_token_stats['total_requests'])
    })

# ─── Routes: Analytics ────────────────────────────────────────────────────────

@app.route('/track-event', methods=['POST'])
def track_event():
    data = request.get_json() or {}
    db = get_db()
    db.execute("""INSERT INTO ui_events (user_id,event_name,page,metadata,session_id) VALUES (?,?,?,?,?)""",
               (session.get('user_id'), data.get('event_name'), data.get('page'),
                json.dumps(data.get('metadata', {})), session.get('session_id')))
    db.commit()
    return jsonify({'status': 'ok'})

@app.route('/api/user/stats')
@login_required
def user_stats():
    """Return cumulative token usage + cost for the current user."""
    db = get_db()
    row = db.execute(
        """SELECT COALESCE(SUM(tokens_used),0)    as total_tokens,
                  COALESCE(SUM(input_tokens),0)   as input_tokens,
                  COALESCE(SUM(output_tokens),0)  as output_tokens,
                  COALESCE(SUM(estimated_cost),0) as total_cost,
                  COUNT(*)                         as total_requests,
                  COALESCE(AVG(latency_seconds),0) as avg_latency
           FROM api_metrics WHERE user_id=?""",
        (session['user_id'],)
    ).fetchone()
    today = db.execute(
        """SELECT COALESCE(SUM(tokens_used),0) as tokens_today,
                  COALESCE(SUM(estimated_cost),0) as cost_today,
                  COUNT(*) as requests_today
           FROM api_metrics WHERE user_id=? AND timestamp >= datetime('now','-1 day')""",
        (session['user_id'],)
    ).fetchone()
    return jsonify({
        'total_tokens':    int(row['total_tokens']),
        'input_tokens':    int(row['input_tokens']),
        'output_tokens':   int(row['output_tokens']),
        'total_cost':      round(float(row['total_cost']), 6),
        'total_requests':  int(row['total_requests']),
        'avg_latency':     round(float(row['avg_latency']), 3),
        'tokens_today':    int(today['tokens_today']),
        'cost_today':      round(float(today['cost_today']), 6),
        'requests_today':  int(today['requests_today']),
    })

# ─── Routes: Admin ────────────────────────────────────────────────────────────

@app.route('/admin')
@admin_required
def admin_redirect():
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/dashboard')
@admin_required
def admin_dashboard():
    db = get_db()

    # Overview metrics
    total_users = db.execute("SELECT COUNT(*) FROM users WHERE role='user'").fetchone()[0]
    active_today = db.execute("""SELECT COUNT(DISTINCT user_id) FROM user_sessions
        WHERE login_time >= datetime('now','-1 day')""").fetchone()[0]
    total_docs = db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
    total_ai = db.execute("SELECT COUNT(*) FROM api_metrics").fetchone()[0]
    cost_today = db.execute("""SELECT COALESCE(SUM(estimated_cost),0) FROM api_metrics
        WHERE timestamp >= datetime('now','-1 day')""").fetchone()[0]
    avg_latency = db.execute("SELECT COALESCE(AVG(latency_seconds),0) FROM api_metrics").fetchone()[0]
    total_errors = db.execute("SELECT COUNT(*) FROM error_logs").fetchone()[0]
    error_rate = round((total_errors / max(total_ai, 1)) * 100, 1)

    # AI requests last 7 days
    ai_daily = db.execute("""SELECT DATE(timestamp) as day, COUNT(*) as cnt,
        COALESCE(SUM(estimated_cost),0) as cost, COALESCE(SUM(tokens_used),0) as tokens,
        COALESCE(AVG(latency_seconds),0) as avg_lat
        FROM api_metrics WHERE timestamp >= datetime('now','-7 days')
        GROUP BY DATE(timestamp) ORDER BY day""").fetchall()

    # UI events
    event_counts = db.execute("""SELECT event_name, COUNT(*) as cnt FROM ui_events
        GROUP BY event_name ORDER BY cnt DESC LIMIT 10""").fetchall()
    page_visits = db.execute("""SELECT page, COUNT(*) as cnt FROM ui_events WHERE event_name='page_view'
        GROUP BY page ORDER BY cnt DESC""").fetchall()

    # DAU last 7 days
    dau = db.execute("""SELECT DATE(login_time) as day, COUNT(DISTINCT user_id) as cnt
        FROM user_sessions WHERE login_time >= datetime('now','-7 days')
        GROUP BY DATE(login_time) ORDER BY day""").fetchall()

    # Top users
    top_users = db.execute("""SELECT u.name, u.email,
        COUNT(DISTINCT d.id) as docs,
        COUNT(DISTINCT s.id) as sessions,
        COALESCE(SUM(a.estimated_cost),0) as cost
        FROM users u
        LEFT JOIN documents d ON d.user_id=u.id
        LEFT JOIN user_sessions s ON s.user_id=u.id
        LEFT JOIN api_metrics a ON a.user_id=u.id
        WHERE u.role='user'
        GROUP BY u.id ORDER BY sessions DESC LIMIT 10""").fetchall()

    # Avg session duration
    avg_session = db.execute("SELECT COALESCE(AVG(duration_seconds),0) FROM user_sessions WHERE duration_seconds IS NOT NULL").fetchone()[0]

    # Success vs error
    success_count = db.execute("SELECT COUNT(*) FROM api_metrics WHERE status='success'").fetchone()[0]
    error_count = db.execute("SELECT COUNT(*) FROM api_metrics WHERE status='error'").fetchone()[0]

    # Recent errors
    recent_errors = db.execute("""SELECT * FROM error_logs ORDER BY timestamp DESC LIMIT 5""").fetchall()

    # Endpoint usage
    endpoint_usage = db.execute("""SELECT endpoint_name, COUNT(*) as cnt,
        AVG(latency_seconds) as avg_lat FROM api_metrics GROUP BY endpoint_name""").fetchall()

    # Sessions per day
    sessions_daily = db.execute("""SELECT DATE(login_time) as day, COUNT(*) as cnt
        FROM user_sessions WHERE login_time >= datetime('now','-7 days')
        GROUP BY DATE(login_time) ORDER BY day""").fetchall()

    return render_template('admin.html',
        total_users=total_users, active_today=active_today,
        total_docs=total_docs, total_ai=total_ai,
        cost_today=round(cost_today, 4), avg_latency=round(avg_latency, 3),
        error_rate=error_rate, total_errors=total_errors,
        ai_daily=[dict(r) for r in ai_daily],
        event_counts=[dict(r) for r in event_counts],
        page_visits=[dict(r) for r in page_visits],
        dau=[dict(r) for r in dau],
        top_users=[dict(r) for r in top_users],
        avg_session=round(avg_session or 0, 1),
        success_count=success_count, error_count=error_count,
        recent_errors=[dict(r) for r in recent_errors],
        endpoint_usage=[dict(r) for r in endpoint_usage],
        sessions_daily=[dict(r) for r in sessions_daily]
    )

@app.route('/admin/users')
@admin_required
def admin_users():
    db = get_db()
    users = db.execute("""SELECT u.*, COUNT(d.id) as doc_count
        FROM users u LEFT JOIN documents d ON d.user_id=u.id
        GROUP BY u.id ORDER BY u.created_at DESC""").fetchall()
    return jsonify([dict(u) for u in users])

@app.errorhandler(Exception)
def handle_exception(e):
    log_error(str(e), traceback.format_exc(), request.endpoint, session.get('user_id'))
    return jsonify({'error': 'Internal server error'}), 500

if __name__ == '__main__':
    init_db()
    app.run(debug=True, host='0.0.0.0', port=5000)