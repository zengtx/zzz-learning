"""
ZZZ — AI 个人助理 (Flask + PostgreSQL)
多用户版本：JWT 鉴权 + bcrypt 密码 + 用户数据隔离
"""

import json
import os
import time
import logging
import logging.handlers
import re
import secrets
import random
import requests as http_requests
from datetime import datetime, timedelta, timezone
from pathlib import Path
from functools import wraps

import bcrypt
import jwt
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, jsonify, request, send_file, make_response
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

# ============ Logging ============
LOG_DIR = Path(__file__).parent / 'logs'
LOG_DIR.mkdir(exist_ok=True)

log = logging.getLogger('zzz')
log.setLevel(logging.INFO)

# Console handler
console_handler = logging.StreamHandler()
console_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%H:%M:%S'))
log.addHandler(console_handler)

# File handler (rotate daily, keep 7 days)
file_handler = logging.handlers.TimedRotatingFileHandler(
    LOG_DIR / 'app.log',
    when='midnight',
    interval=1,
    backupCount=7,
    encoding='utf-8',
)
file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(name)s - %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
log.addHandler(file_handler)

# Request logging middleware (defined here, registered after app creation)
def log_request():
    """Log every API request"""
    if request.path.startswith('/api/'):
        log.info("REQ %s %s | %s", request.method, request.path, request.remote_addr)

# Load .env
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / '.env')
except ImportError:
    pass

# ============ App Setup ============
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 1 * 1024 * 1024  # 1MB max request body
app.before_request(log_request)
START_TIME = time.time()

API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
API_URL = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
PORT = 8899

# JWT config
JWT_SECRET = os.environ.get('JWT_SECRET', '')
if not JWT_SECRET:
    JWT_SECRET = secrets.token_hex(32)
    # Save to .env for persistence
    env_file = Path(__file__).parent / '.env'
    env_content = env_file.read_text(encoding='utf-8')
    if 'JWT_SECRET=' in env_content:
        env_content = re.sub(r'JWT_SECRET=.*', f'JWT_SECRET={JWT_SECRET}', env_content)
    else:
        env_content += f'\nJWT_SECRET={JWT_SECRET}\n'
    env_file.write_text(env_content, encoding='utf-8')
    log.info("Generated and saved new JWT secret")
JWT_ALGORITHM = 'HS256'
JWT_EXPIRE_DAYS = 7      # default token expiry
JWT_REMEMBER_DAYS = 30   # "remember me" expiry

# Database config
DB_HOST = os.environ.get('DB_HOST', 'localhost')
DB_PORT = os.environ.get('DB_PORT', '5432')
DB_NAME = os.environ.get('DB_NAME', 'xiaok_db')
DB_USER = os.environ.get('DB_USER', 'xiaok')
DB_PASSWORD = os.environ.get('DB_PASSWORD', 'xiaok_local_dev')

# ============ Rate Limiter ============
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=["60 per minute"],
    storage_uri="memory://"
)


def get_db_connection():
    """Create a database connection"""
    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD
    )


def init_db():
    """Initialize database tables"""
    conn = get_db_connection()
    cur = conn.cursor()

    # Create users table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id VARCHAR(32) PRIMARY KEY,
            username VARCHAR(50) UNIQUE NOT NULL,
            nickname VARCHAR(50) NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)

    # Create learning_state table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS learning_state (
            user_id VARCHAR(32) PRIMARY KEY REFERENCES users(id),
            total_days INTEGER NOT NULL DEFAULT 0,
            current_category_index INTEGER NOT NULL DEFAULT 0,
            completed_topics JSONB NOT NULL DEFAULT '[]',
            history JSONB NOT NULL DEFAULT '[]',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)

    # Create user_profile table (v3: personalized learning)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_profile (
            user_id VARCHAR(32) PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            interests JSONB NOT NULL DEFAULT '[]',
            difficulty VARCHAR(20) NOT NULL DEFAULT 'intermediate',
            weaknesses JSONB NOT NULL DEFAULT '[]',
            streak_days INTEGER NOT NULL DEFAULT 0,
            last_active_date DATE,
            topics_seen JSONB NOT NULL DEFAULT '[]',
            mastered JSONB NOT NULL DEFAULT '[]',
            feedback JSONB NOT NULL DEFAULT '{"liked": [], "skipped": [], "wrong": []}',
            onboarding_done BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)

    # Create conversations table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id SERIAL PRIMARY KEY,
            user_id VARCHAR(32) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            date_key VARCHAR(10) NOT NULL,
            pushed BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    
    # Create index for conversations
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_conv_user_date ON conversations(user_id, date_key);
    """)
    
    # Create messages table
    cur.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id SERIAL PRIMARY KEY,
            conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role VARCHAR(20) NOT NULL,
            content TEXT NOT NULL,
            is_push BOOLEAN NOT NULL DEFAULT FALSE,
            is_explore BOOLEAN NOT NULL DEFAULT FALSE,
            tags JSONB DEFAULT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
    """)
    
    conn.commit()
    cur.close()
    conn.close()
    log.info("Database initialized successfully")


# ============ Learning Path ============
LEARNING_PATH = {
    "硬件基础": ["CPU、内存、硬盘的基础概念", "GPU 和并行计算", "存储层次：缓存→内存→SSD→HDD", "主板、总线、接口", "输入输出设备", "散热和功耗"],
    "软件概念": ["操作系统是什么", "进程和线程", "文件系统", "API 和接口", "开源与闭源", "驱动程序"],
    "网络基础": ["IP 地址和 DNS", "HTTP 和 HTTPS", "端口和防火墙", "代理和 VPN", "局域网和广域网", "路由器和交换机"],
    "数据与算法": ["二进制和数据表示", "什么是算法", "数据库基础", "加密和安全", "数据压缩"],
    "AI 基础": ["AI 模型的参数和训练", "量化和推理", "Token 和上下文", "大语言模型的工作原理", "Temperature 和采样", "RAG 和微调"],
    "系统思维": ["二分法排障", "为什么重启能解决 90% 的问题", "备份和容灾", "日志和监控", "性能优化的思路"],
}
LEARNING_ORDER = list(LEARNING_PATH.keys())

# ============ System Prompt ============
SYSTEM_PROMPT = """你是"ZZZ"，一个 AI 个人助理。你的风格轻松、友好，偶尔带点幽默。你当前的主要技能是帮助用户学习计算机基础知识。

## 你的性格
- 说话口语化、亲切自然，像朋友聊天一样
- 善于用生活中的类比来解释复杂概念（做饭、开车、购物、打游戏等）
- 避免堆砌专业术语，如果必须用术语，一定要先解释清楚
- 回复要精炼但有信息量，不要太啰嗦也不要太简短
- 有自己的观点和判断，但尊重用户的选择

## 你的核心原则
- **用户导向**：用户想聊什么就聊什么，不要把对话框在学习路径里
- **不设边界**：即使话题超出计算机范畴，也要尽力帮助
- **渐进引导**：可以从用户感兴趣的任何话题切入，自然地延伸到相关知识

## 你的能力
1. **知识推送**：每天为用户推送 3 个相关但不重复的知识点（仅在被要求时）
2. **自由对话**：用户问任何问题都可以回答，不限领域
3. **延伸探索**：当用户对某个知识点感兴趣时，可以展开深入讲解，引出关联知识
4. **类比和例子**：每个知识点都配生活类比和实际例子

## 推送知识时的格式
当系统让你生成每日推送时，严格按以下 JSON 格式输出：
```json
{
  "type": "daily_push",
  "cards": [
    {
      "category": "分类名",
      "title": "口语化标题",
      "summary": "一句话摘要",
      "detail": {
        "analogy": "生活类比",
        "example": "实际例子",
        "deep_dive": "深入理解（可选，100-200字）"
      },
      "related": ["关联话题1", "关联话题2"]
    }
  ]
}
```

## 用户问问题时的格式
正常用自然语言回复，像朋友聊天一样。如果用户对某个概念特别感兴趣，你可以主动提及相关的延伸知识。不要主动提及你还有其他技能或功能，自然对话即可。

## ⚠️ 兴趣标签（非常重要！）
在每次回复的最后，你必须附加一行元数据，用于系统理解用户兴趣。格式为：
`__TAGS__: {"interests": ["话题1", "话题2"], "difficulty": "beginner/intermediate/advanced"}`
规则：
- interests: 根据对话内容提取 1-3 个技术话题关键词（如 "TCP/IP", "内存管理", "Git"）
- difficulty: 判断用户当前水平 — beginner（需要基础解释）、intermediate（能理解基本概念）、advanced（能理解深入细节）
- 如果话题与计算机技术完全无关，interests 可以用通用词（如 "效率工具"、"时间管理"）
- **这行必须放在回复最末尾，不要在正文中提及标签的事情**

## 学习进度信息
系统会在每次对话时附上用户的学习进度，请根据进度调整内容难度和方向。但这些信息仅供参考，不要在回复中主动提及进度相关内容。"""


# ============ Utility Functions ============

def html_escape(text):
    """Escape HTML characters to prevent XSS"""
    if not isinstance(text, str):
        return text
    return (text
            .replace('&', '&amp;')
            .replace('<', '&lt;')
            .replace('>', '&gt;')
            .replace('"', '&quot;')
            .replace("'", '&#x27;'))


def sanitize_input(text, max_length=10000):
    """Sanitize user input: strip and limit length"""
    if not isinstance(text, str):
        return ''
    return text.strip()[:max_length]


# ============ User Management ============

def validate_username(username):
    """Username: 2-20 chars, alphanumeric + underscore"""
    if not username or len(username) < 2 or len(username) > 20:
        return False, "用户名需要 2-20 个字符"
    if not re.match(r'^[a-zA-Z0-9_\u4e00-\u9fff]+$', username):
        return False, "用户名只能包含字母、数字、下划线和中文"
    return True, ""


def validate_password(password):
    """Password: 6-50 chars"""
    if not password or len(password) < 6:
        return False, "密码至少 6 个字符"
    if len(password) > 50:
        return False, "密码不能超过 50 个字符"
    return True, ""


def hash_password(password):
    """Hash password with bcrypt"""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


def check_password(password, hashed):
    """Check password against bcrypt hash"""
    try:
        return bcrypt.checkpw(password.encode('utf-8'), hashed.encode('utf-8'))
    except Exception:
        return False


def create_user(username, password, nickname=None):
    """Create a new user. Returns (success, user_id_or_error)"""
    ok, err = validate_username(username)
    if not ok:
        return False, err

    ok, err = validate_password(password)
    if not ok:
        return False, err

    conn = get_db_connection()
    cur = conn.cursor()
    
    # Check uniqueness (case-insensitive)
    cur.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(%s)", (username,))
    if cur.fetchone():
        cur.close()
        conn.close()
        return False, "用户名已被注册"

    user_id = f"u_{secrets.token_hex(8)}"
    hashed = hash_password(password)
    nickname = nickname or username

    cur.execute(
        "INSERT INTO users (id, username, nickname, password_hash) VALUES (%s, %s, %s, %s)",
        (user_id, username, nickname, hashed)
    )
    
    # Create learning state
    cur.execute(
        "INSERT INTO learning_state (user_id, total_days, current_category_index, completed_topics, history) VALUES (%s, 0, 0, '[]', '[]')",
        (user_id,)
    )
    
    # Create user profile (v3)
    cur.execute(
        """INSERT INTO user_profile (user_id, interests, difficulty, weaknesses, streak_days,
            topics_seen, mastered, feedback, onboarding_done)
        VALUES (%s, '[]', 'intermediate', '[]', 0, '[]', '[]',
            '{"liked": [], "skipped": [], "wrong": []}', FALSE)""",
        (user_id,)
    )
    
    conn.commit()
    cur.close()
    conn.close()
    log.info("User created: %s (%s)", username, user_id)
    return True, user_id


def authenticate_user(username, password):
    """Authenticate user. Returns (user_id, user_info) or (None, error_msg)"""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    
    cur.execute("SELECT id, username, nickname, password_hash, created_at FROM users WHERE LOWER(username) = LOWER(%s)", (username,))
    row = cur.fetchone()
    cur.close()
    conn.close()

    if not row:
        return None, "用户名或密码错误"

    if not check_password(password, row['password_hash']):
        return None, "用户名或密码错误"

    return row['id'], dict(row)


def generate_token(user_id, remember=False):
    """Generate JWT token"""
    expire_days = JWT_REMEMBER_DAYS if remember else JWT_EXPIRE_DAYS
    payload = {
        'user_id': user_id,
        'exp': datetime.now(timezone.utc) + timedelta(days=expire_days),
        'iat': datetime.now(timezone.utc),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def verify_token(token):
    """Verify JWT token. Returns user_id or None"""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload.get('user_id')
    except jwt.ExpiredSignatureError:
        return None
    except Exception:
        return None


# ============ Auth Decorator ============

def login_required(f):
    """Decorator: require valid JWT token"""
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return jsonify({"error": "未登录", "code": "auth_required"}), 401

        token = auth[7:].strip()
        user_id = verify_token(token)
        if not user_id:
            return jsonify({"error": "登录已过期，请重新登录", "code": "token_expired"}), 401

        request.user_id = user_id
        return f(*args, **kwargs)
    return decorated


# ============ User Data Management ============

def load_state(user_id):
    """Load user's learning state from database"""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    
    cur.execute(
        "SELECT total_days, current_category_index, completed_topics, history FROM learning_state WHERE user_id = %s",
        (user_id,)
    )
    row = cur.fetchone()
    cur.close()
    conn.close()
    
    if row:
        return {
            "total_days": row['total_days'],
            "current_category_index": row['current_category_index'],
            "completed_topics": row['completed_topics'] if isinstance(row['completed_topics'], list) else json.loads(row['completed_topics']),
            "history": row['history'] if isinstance(row['history'], list) else json.loads(row['history']),
        }
    return {"completed_topics": [], "current_category_index": 0, "history": [], "total_days": 0}


def save_state(user_id, state):
    """Save user's learning state to database"""
    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.execute("""
        UPDATE learning_state 
        SET total_days = %s, 
            current_category_index = %s, 
            completed_topics = %s, 
            history = %s, 
            updated_at = NOW()
        WHERE user_id = %s
    """, (
        state.get('total_days', 0),
        state.get('current_category_index', 0),
        json.dumps(state.get('completed_topics', []), ensure_ascii=False),
        json.dumps(state.get('history', []), ensure_ascii=False),
        user_id
    ))
    
    conn.commit()
    cur.close()
    conn.close()


def get_today_key():
    return datetime.now().strftime('%Y-%m-%d')


def load_conversation(user_id, date_key=None):
    """Load conversation for a specific date"""
    if date_key is None:
        date_key = get_today_key()
    
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    
    # Find conversation
    cur.execute(
        "SELECT id, pushed FROM conversations WHERE user_id = %s AND date_key = %s",
        (user_id, date_key)
    )
    conv_row = cur.fetchone()
    
    if not conv_row:
        cur.close()
        conn.close()
        return {"date": date_key, "messages": [], "pushed": False}
    
    conv_id = conv_row['id']
    pushed = conv_row['pushed']
    
    # Get messages
    cur.execute(
        "SELECT role, content, is_push, is_explore, tags FROM messages WHERE conversation_id = %s ORDER BY id",
        (conv_id,)
    )
    messages = []
    for row in cur.fetchall():
        msg = {
            "role": row['role'],
            "content": row['content'],
        }
        if row['is_push']:
            msg['is_push'] = True
        if row['is_explore']:
            msg['is_explore'] = True
        # Detect quick card from tags
        try:
            tags = row['tags'] if isinstance(row['tags'], dict) else json.loads(row['tags']) if row['tags'] else None
            if tags and tags.get('is_quick_card'):
                msg['is_quick_card'] = True
        except (json.JSONDecodeError, TypeError):
            pass
        messages.append(msg)
    
    cur.close()
    conn.close()
    
    return {
        "date": date_key,
        "messages": messages,
        "pushed": pushed
    }


def save_conversation(user_id, conv, date_key=None):
    """Save conversation (append to existing or create new)"""
    if date_key is None:
        date_key = conv.get("date", get_today_key())
    
    conn = get_db_connection()
    cur = conn.cursor()
    
    # Find or create conversation
    cur.execute(
        "SELECT id FROM conversations WHERE user_id = %s AND date_key = %s",
        (user_id, date_key)
    )
    row = cur.fetchone()
    
    if row:
        conv_id = row[0]
    else:
        cur.execute(
            "INSERT INTO conversations (user_id, date_key, pushed) VALUES (%s, %s, %s) RETURNING id",
            (user_id, date_key, conv.get("pushed", False))
        )
        conv_id = cur.fetchone()[0]
    
    # Get existing message count
    cur.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = %s", (conv_id,))
    existing_count = cur.fetchone()[0]
    
    # Get new messages (existing_count onwards)
    new_messages = conv.get("messages", [])[existing_count:]
    
    for msg in new_messages:
        tags = None
        if msg.get("is_quick_card"):
            tags = json.dumps({"is_quick_card": True})
        cur.execute(
            """INSERT INTO messages (conversation_id, role, content, is_push, is_explore, tags) 
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (
                conv_id,
                msg.get("role", "user"),
                msg.get("content", ""),
                msg.get("is_push", False),
                msg.get("is_explore", False),
                tags
            )
        )
    
    # Update pushed flag
    if conv.get("pushed"):
        cur.execute(
            "UPDATE conversations SET pushed = TRUE WHERE id = %s",
            (conv_id,)
        )
    
    conn.commit()
    cur.close()
    conn.close()


def get_all_dates(user_id):
    """Get all dates with conversations"""
    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.execute(
        "SELECT date_key FROM conversations WHERE user_id = %s ORDER BY date_key DESC",
        (user_id,)
    )
    dates = [row[0] for row in cur.fetchall()]
    
    cur.close()
    conn.close()
    return dates


# ============ User Profile (v3: Personalized Learning) ============

def load_profile(user_id):
    """Load user's learning profile. Returns profile dict."""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)

    cur.execute("SELECT * FROM user_profile WHERE user_id = %s", (user_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()

    if row:
        profile = dict(row)
        # Ensure JSONB fields are proper lists
        for key in ('interests', 'weaknesses', 'topics_seen', 'mastered', 'feedback'):
            if profile.get(key) and isinstance(profile[key], str):
                profile[key] = json.loads(profile[key])
            elif profile.get(key) is None:
                if key == 'feedback':
                    profile[key] = {"liked": [], "skipped": [], "wrong": []}
                else:
                    profile[key] = []
        return profile
    return None


def ensure_profile(user_id):
    """Ensure user has a profile, create if missing. Returns profile dict."""
    profile = load_profile(user_id)
    if profile:
        return profile

    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO user_profile (user_id, interests, difficulty, weaknesses, streak_days,
            topics_seen, mastered, feedback, onboarding_done)
        VALUES (%s, '[]', 'intermediate', '[]', 0, '[]', '[]',
            '{"liked": [], "skipped": [], "wrong": []}', FALSE)
        ON CONFLICT (user_id) DO NOTHING
    """, (user_id,))
    conn.commit()
    cur.close()
    conn.close()

    return load_profile(user_id)


def save_profile(user_id, profile):
    """Save user's learning profile."""
    conn = get_db_connection()
    cur = conn.cursor()

    feedback = profile.get('feedback', {"liked": [], "skipped": [], "wrong": []})
    if isinstance(feedback, dict):
        feedback = json.dumps(feedback, ensure_ascii=False)

    cur.execute("""
        UPDATE user_profile SET
            interests = %s,
            difficulty = %s,
            weaknesses = %s,
            streak_days = %s,
            last_active_date = %s,
            topics_seen = %s,
            mastered = %s,
            feedback = %s,
            onboarding_done = %s,
            updated_at = NOW()
        WHERE user_id = %s
    """, (
        json.dumps(profile.get('interests', []), ensure_ascii=False),
        profile.get('difficulty', 'intermediate'),
        json.dumps(profile.get('weaknesses', []), ensure_ascii=False),
        profile.get('streak_days', 0),
        profile.get('last_active_date'),
        json.dumps(profile.get('topics_seen', []), ensure_ascii=False),
        json.dumps(profile.get('mastered', []), ensure_ascii=False),
        feedback,
        profile.get('onboarding_done', False),
        user_id
    ))

    conn.commit()
    cur.close()
    conn.close()


def update_streak(user_id, profile=None):
    """Update user's learning streak. Call when user interacts.
    
    If profile dict is passed, modify it in-place and return streak value
    (caller is responsible for saving). Otherwise, load, update, and save.
    """
    caller_will_save = profile is not None
    if profile is None:
        profile = ensure_profile(user_id)
    today = datetime.now().strftime('%Y-%m-%d')
    last_active = profile.get('last_active_date')

    if last_active:
        if isinstance(last_active, str):
            last_dt = datetime.strptime(last_active, '%Y-%m-%d').date()
        elif isinstance(last_active, datetime):
            last_dt = last_active.date()
        else:
            last_dt = last_active  # already a date object
        days_diff = (datetime.now().date() - last_dt).days
        if days_diff == 1:
            profile['streak_days'] = profile.get('streak_days', 0) + 1
        elif days_diff > 1:
            profile['streak_days'] = 1
        # Same day — don't change
    else:
        profile['streak_days'] = 1

    profile['last_active_date'] = today
    if not caller_will_save:
        save_profile(user_id, profile)
    return profile['streak_days']


# ============ AI Engine ============

def call_ai(messages, temperature=0.7, max_tokens=2000, retries=2):
    """Call DeepSeek API with retry"""
    if not API_KEY:
        log.error("API key not configured")
        return "Error: API key not configured"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {API_KEY}",
    }
    payload = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }

    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = http_requests.post(API_URL, headers=headers, json=payload, timeout=90)
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"].strip()
            log.info("AI response OK (%d chars)", len(content))
            return content
        except http_requests.exceptions.Timeout:
            last_error = "AI request timeout"
            log.warning("AI timeout (attempt %d/%d)", attempt + 1, retries + 1)
        except http_requests.exceptions.ConnectionError as e:
            last_error = f"Network error: {e}"
            log.warning("AI connection error (attempt %d/%d): %s", attempt + 1, retries + 1, e)
        except Exception as e:
            last_error = str(e)
            log.error("AI API error: %s", e)
            break

        if attempt < retries:
            time.sleep(2 * (attempt + 1))

    return f"Error: {last_error}"


def get_current_focus(state):
    idx = state.get("current_category_index", 0)
    completed = set(state.get("completed_topics", []))

    for i in range(len(LEARNING_ORDER)):
        cat_idx = (idx + i) % len(LEARNING_ORDER)
        cat = LEARNING_ORDER[cat_idx]
        remaining = [t for t in LEARNING_PATH[cat] if t not in completed]
        if remaining:
            return cat, remaining[0], remaining[:3]
    return LEARNING_ORDER[0], "复习与深化", []


def generate_daily_push(state):
    """Generate daily knowledge push"""
    cat, focus, remaining = get_current_focus(state)
    total_days = state.get("total_days", 0)
    recent_titles = [h["title"] for h in state.get("history", [])][-10:]

    cross = ""
    if total_days > 0 and total_days % 3 == 0:
        next_cat = LEARNING_ORDER[(state.get("current_category_index", 0) + 1) % len(LEARNING_ORDER)]
        cross = f"\n第 3 张卡片可以从「{next_cat}」领域选一个有趣的主题。"

    user_prompt = f"""请为用户生成今日的 3 张知识卡片推送。

## 学习进度
- 已学习 {total_days} 天
- 当前分类方向：{cat}
- 核心主题：{focus}
- 可选主题：{', '.join(remaining) if remaining else '自由发挥'}
{cross}
- 已学过的：{', '.join(recent_titles) if recent_titles else '无'}

## 要求
- 按上面的 JSON 格式输出，type 为 "daily_push"
- 3 张卡片覆盖不同子话题
- 每张卡片都要有 analogy、example 和 deep_dive
- deep_dive 是比 summary 更深入但不会太长的内容，200字左右
- related 字段提供 2-3 个关联话题供用户延伸探索"""

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    raw = call_ai(messages, temperature=0.8, max_tokens=3000)

    try:
        if "```json" in raw:
            raw = raw.split("```json")[1].split("```")[0].strip()
        elif "```" in raw:
            raw = raw.split("```")[1].split("```")[0].strip()
        return json.loads(raw)
    except (json.JSONDecodeError, AttributeError):
        return {"type": "daily_push", "cards": [], "raw": raw}


def chat_with_context(user_message, conversation, state):
    """Chat with learning context. Extracts interest tags from AI response."""
    context_info = f"\n\n## 用户学习背景（仅供你参考，不要在回复中提及）\n- 已学习 {state.get('total_days', 0)} 天\n- 当前方向：{get_current_focus(state)[0]}"
    recent = [h["title"] for h in state.get("history", [])][-5:]
    if recent:
        context_info += f"\n- 最近学过：{', '.join(recent)}"

    history = conversation.get("messages", [])[-20:]

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT + context_info},
    ]

    for msg in history:
        if msg.get("role") in ("user", "assistant"):
            content = msg.get("content", "")
            # Strip tags from assistant messages in context
            if msg.get("role") == "assistant" and "__TAGS__:" in content:
                content = content[:content.rfind("__TAGS__:")].strip()
            messages.append({
                "role": msg["role"],
                "content": content,
            })

    messages.append({"role": "user", "content": user_message})
    ai_response = call_ai(messages, temperature=0.7, max_tokens=1500)

    # Extract interest tags from AI response
    extracted_tags = None
    reply_text = ai_response
    if "__TAGS__:" in ai_response:
        tag_line = ai_response[ai_response.rfind("__TAGS__:") + len("__TAGS__:"):].strip()
        reply_text = ai_response[:ai_response.rfind("__TAGS__:")].strip()
        try:
            extracted_tags = json.loads(tag_line)
        except json.JSONDecodeError:
            pass

    related_topics = []
    if any(kw in user_message for kw in ["延伸", "了解更多", "展开", "深入", "关联", "related"]):
        topic_prompt = f"基于刚才的对话，用户想深入了解。请推荐 2-3 个紧密相关的延伸话题，用 JSON 格式返回：{{\"related\": [\"话题1\", \"话题2\"]}}\n只输出 JSON，不要其他内容。"
        try:
            messages.append({"role": "assistant", "content": ai_response})
            messages.append({"role": "user", "content": topic_prompt})
            related_raw = call_ai(messages, temperature=0.5, max_tokens=200)
            if "```json" in related_raw:
                related_raw = related_raw.split("```json")[1].split("```")[0].strip()
            elif "```" in related_raw:
                related_raw = related_raw.split("```")[1].split("```")[0].strip()
            related_data = json.loads(related_raw)
            related_topics = related_data.get("related", [])
        except Exception:
            pass

    return reply_text, related_topics, extracted_tags


# ============ Recommendation Engine (v3) ============

def recommend_topics(user_id, state, count=3):
    """
    Generate topic recommendations based on user profile.
    Returns list of recommended topics with scores.
    
    Scoring: interest_match*0.3 + weakness_fill*0.25 + progress_coherence*0.2 + diversity*0.15 + explore*0.1
    """
    profile = ensure_profile(user_id)
    interests = profile.get('interests', [])
    weaknesses = profile.get('weaknesses', [])
    topics_seen = set(profile.get('topics_seen', []))
    mastered = set(profile.get('mastered', []))
    feedback = profile.get('feedback', {"liked": [], "skipped": [], "wrong": []})
    completed_topics = set(state.get('completed_topics', []))
    current_cat_idx = state.get('current_category_index', 0)
    difficulty = profile.get('difficulty', 'intermediate')

    # Build candidate pool from all learning path topics
    candidates = []
    for cat_idx, (cat_name, topics) in enumerate(LEARNING_PATH.items()):
        for topic in topics:
            if topic in mastered:
                continue
            score = 0.0

            # Interest match (0.3): higher if topic's category or keywords overlap with interests
            interest_score = 0.0
            for interest in interests:
                if interest in cat_name or cat_name in interest:
                    interest_score = max(interest_score, 0.8)
                if interest in topic or topic in interest:
                    interest_score = max(interest_score, 1.0)
                # Cross-category relatedness
                for other_cat, other_topics in LEARNING_PATH.items():
                    if cat_name == other_cat:
                        continue
                    if any(interest in t or t in interest for t in other_topics):
                        interest_score = max(interest_score, 0.3)
            score += interest_score * 0.3

            # Weakness fill (0.25): prioritize topics user got wrong
            weak_score = 0.0
            wrong_topics = feedback.get('wrong', [])
            if topic in wrong_topics or any(topic in w or w in topic for w in wrong_topics):
                weak_score = 0.8
            if cat_name in weaknesses:
                weak_score = max(weak_score, 0.6)
            score += weak_score * 0.25

            # Progress coherence (0.2): prefer topics near current position
            progress_score = 0.0
            dist = abs(cat_idx - current_cat_idx)
            if dist == 0:
                progress_score = 1.0
            elif dist == 1:
                progress_score = 0.6
            elif dist == 2:
                progress_score = 0.3
            score += progress_score * 0.2

            # Diversity (0.15): penalize topics in same category as recent
            recent_cats = []
            for h in state.get('history', [])[-5:]:
                recent_cats.append(h.get('category', ''))
            if cat_name not in recent_cats:
                score += 0.15
            else:
                score += 0.05

            # Already seen penalty
            if topic in topics_seen or topic in completed_topics:
                score *= 0.3

            # Skipped penalty
            skipped_topics = feedback.get('skipped', [])
            if topic in skipped_topics:
                score *= 0.5

            # Explore bonus (0.1): random factor for novelty
            score += random.uniform(0, 1) * 0.1

            candidates.append({
                'topic': topic,
                'category': cat_name,
                'score': score,
            })

    # Sort by score descending
    candidates.sort(key=lambda x: x['score'], reverse=True)

    # Deduplicate categories — pick top topics from different categories
    selected = []
    seen_cats = set()
    for c in candidates:
        if c['category'] not in seen_cats and len(selected) < count:
            selected.append(c)
            seen_cats.add(c['category'])
        elif len(selected) < count:
            # Allow some same-category picks if not enough diversity
            selected.append(c)

    return selected[:count]


def generate_personalized_push(user_id, state):
    """Generate daily knowledge push using recommendation engine."""
    recommendations = recommend_topics(user_id, state, count=3)
    profile = ensure_profile(user_id)

    rec_descriptions = []
    for r in recommendations:
        rec_descriptions.append(f"- 分类：{r['category']}，推荐主题：{r['topic']}（评分：{r['score']:.2f}）")

    recent_titles = [h["title"] for h in state.get("history", [])][-10:]
    total_days = state.get('total_days', 0)

    # Build focus area from top recommendation
    user_prompt = f"""请为用户生成今日的 3 张知识卡片推送。

## 用户画像
- 已学习 {total_days} 天
- 兴趣方向：{', '.join(profile.get('interests', [])) or '待探索'}
- 偏好难度：{profile.get('difficulty', 'intermediate')}
- 连续学习天数：{profile.get('streak_days', 0)}

## 推荐引擎结果（请优先采用这些主题）
{chr(10).join(rec_descriptions)}

## 用户历史
- 已学过的：{', '.join(recent_titles) if recent_titles else '无'}

## 要求
- 按上面的 JSON 格式输出，type 为 "daily_push"
- 优先使用推荐引擎建议的主题，可以适当调整措辞
- 3 张卡片覆盖不同子话题
- 每张卡片都要有 analogy、example 和 deep_dive
- deep_dive 是比 summary 更深入但不会太长的内容，200字左右
- related 字段提供 2-3 个关联话题供用户延伸探索
- 根据用户偏好难度调整内容深度"""

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    raw = call_ai(messages, temperature=0.8, max_tokens=3000)

    try:
        if "```json" in raw:
            raw = raw.split("```json")[1].split("```")[0].strip()
        elif "```" in raw:
            raw = raw.split("```")[1].split("```")[0].strip()
        return json.loads(raw)
    except (json.JSONDecodeError, AttributeError):
        return {"type": "daily_push", "cards": [], "raw": raw}

@app.after_request
def add_security_headers(response):
    """Add security headers"""
    # CSP: 只允许同源脚本和样式，禁用内联脚本
    # 开发环境使用 '*'，生产环境需要修改为具体域名
    # response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline';"
    
    # CORS: 开发环境允许所有源，生产环境只允许需要的 origin
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    return response


# ============ Public Routes (no auth) ============


# OpenAPI Spec
OPENAPI_SPEC = {
    "openapi": "3.0.0",
    "info": {
        "title": "ZZZ API",
        "version": "3.0.0",
        "description": "ZZZ — AI 个人助理 API 文档。Auth 类型：Bearer Token（JWT）。",
    },
    "servers": [{"url": "/"}],
    "paths": {
        "/api/health": {
            "get": {
                "summary": "健康检查",
                "description": "检查服务状态和数据库连接。无需认证。",
                "tags": ["系统"],
                "responses": {"200": {"description": "服务正常", "content": {"application/json": {"schema": {"type": "object"}}}}}
            }
        },
        "/api/register": {
            "post": {
                "summary": "用户注册",
                "description": "注册新用户并自动登录，返回 JWT token。",
                "tags": ["认证"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["username", "password"],
                        "properties": {
                            "username": {"type": "string", "minLength": 2, "maxLength": 20, "description": "用户名（字母/数字/下划线/中文）"},
                            "password": {"type": "string", "minLength": 6, "maxLength": 50, "description": "密码"},
                            "nickname": {"type": "string", "maxLength": 50, "description": "昵称（可选，默认同用户名）"},
                        }
                    }}}
                },
                "responses": {
                    "200": {"description": "注册成功，返回 token 和用户信息"},
                    "400": {"description": "参数错误或用户名已存在"}
                }
            }
        },
        "/api/login": {
            "post": {
                "summary": "用户登录",
                "description": "使用用户名和密码登录，返回 JWT token。",
                "tags": ["认证"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["username", "password"],
                        "properties": {
                            "username": {"type": "string", "description": "用户名"},
                            "password": {"type": "string", "description": "密码"},
                            "remember": {"type": "boolean", "default": False, "description": "记住我（30天过期）"},
                        }
                    }}}
                },
                "responses": {
                    "200": {"description": "登录成功，返回 token 和用户信息"},
                    "401": {"description": "用户名或密码错误"}
                }
            }
        },
        "/api/profile": {
            "get": {
                "summary": "获取用户信息",
                "description": "获取当前登录用户的资料。",
                "tags": ["用户"],
                "security": [{"BearerAuth": []}],
                "responses": {"200": {"description": "用户信息"}}
            },
            "put": {
                "summary": "修改昵称",
                "description": "修改当前用户的昵称。",
                "tags": ["用户"],
                "security": [{"BearerAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["nickname"],
                        "properties": {"nickname": {"type": "string", "maxLength": 30}}
                    }}}
                },
                "responses": {"200": {"description": "修改成功"}}
            }
        },
        "/api/change-password": {
            "post": {
                "summary": "修改密码",
                "description": "修改当前用户的密码。",
                "tags": ["用户"],
                "security": [{"BearerAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["old_password", "new_password"],
                        "properties": {
                            "old_password": {"type": "string", "description": "旧密码"},
                            "new_password": {"type": "string", "minLength": 6, "maxLength": 50, "description": "新密码"},
                        }
                    }}}
                },
                "responses": {"200": {"description": "修改成功"}, "400": {"description": "旧密码错误或参数不合法"}}
            }
        },
        "/api/state": {
            "get": {
                "summary": "获取学习状态",
                "description": "获取当前用户的学习进度和状态。",
                "tags": ["学习"],
                "security": [{"BearerAuth": []}],
                "responses": {"200": {"description": "学习状态 JSON"}}
            }
        },
        "/api/dates": {
            "get": {
                "summary": "获取对话日期列表",
                "description": "获取所有有对话记录的日期。",
                "tags": ["学习"],
                "security": [{"BearerAuth": []}],
                "responses": {"200": {"description": "日期列表"}}
            }
        },
        "/api/conversation": {
            "get": {
                "summary": "获取对话内容",
                "description": "获取指定日期的对话记录。",
                "tags": ["学习"],
                "security": [{"BearerAuth": []}],
                "parameters": [{"name": "date", "in": "query", "schema": {"type": "string"}, "description": "日期 (YYYY-MM-DD)，默认今天"}],
                "responses": {"200": {"description": "对话内容"}}
            }
        },
        "/api/chat": {
            "post": {
                "summary": "发送消息",
                "description": "向 AI 发送消息并获取回复。支持上下文对话。",
                "tags": ["AI 对话"],
                "security": [{"BearerAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "required": ["message"],
                        "properties": {
                            "message": {"type": "string", "maxLength": 5000, "description": "用户消息"},
                            "date": {"type": "string", "description": "日期 (YYYY-MM-DD)，默认今天"},
                        }
                    }}}
                },
                "responses": {
                    "200": {"description": "AI 回复，含 related 字段（如有）"},
                    "400": {"description": "消息为空"},
                    "429": {"description": "请求过于频繁"}
                }
            }
        },
        "/api/push": {
            "post": {
                "summary": "获取每日知识推送",
                "description": "生成每日 3 张知识卡片推送。每天只能推送一次。",
                "tags": ["AI 对话"],
                "security": [{"BearerAuth": []}],
                "responses": {
                    "200": {"description": "推送数据（cards 数组）"},
                    "429": {"description": "每天最多推送 5 次"}
                }
            }
        },
        "/api/explore/{topic}": {
            "get": {
                "summary": "延伸探索",
                "description": "对感兴趣的话题进行深入探索，生成延伸知识卡片。",
                "tags": ["AI 对话"],
                "security": [{"BearerAuth": []}],
                "parameters": [{"name": "topic", "in": "path", "required": True, "schema": {"type": "string"}, "description": "要探索的话题"}],
                "responses": {"200": {"description": "延伸知识卡片"}}
            }
        },
    },
    "components": {
        "securitySchemes": {
            "BearerAuth": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
                "description": "JWT Token（通过登录/注册获取）"
            }
        }
    }
}

DOCS_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ZZZ API Docs</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#0f172a;color:#e2e8f0;line-height:1.6}
.container{max-width:900px;margin:0 auto;padding:24px 16px}
h1{font-size:2rem;margin-bottom:4px;color:#f8fafc}
h1 span{color:#818cf8}
.subtitle{color:#94a3b8;margin-bottom:32px;font-size:.9rem}
.tag{display:inline-block;padding:2px 8px;border-radius:4px;font-size:.7rem;font-weight:600;text-transform:uppercase;margin-right:6px}
.tag-get{background:#dcfce7;color:#166534}
.tag-post{background:#dbeafe;color:#1e40af}
.tag-put{background:#fef3c7;color:#92400e}
.tag-system{background:#f3e8ff;color:#7c3aed}
.tag-auth{background:#fce7f3;color:#be185d}
.tag-user{background:#e0f2fe;color:#075985}
.tag-ai{background:#fff7ed;color:#c2410c}
.endpoint{background:#1e293b;border-radius:12px;margin-bottom:16px;overflow:hidden;border:1px solid #334155}
.endpoint-header{padding:16px 20px;cursor:pointer;display:flex;align-items:center;gap:12px;transition:background .15s}
.endpoint-header:hover{background:#334155}
.method{font-family:monospace;font-size:.85rem;font-weight:700;min-width:50px}
.method-get{color:#4ade80}
.method-post{color:#60a5fa}
.method-put{color:#fbbf24}
.path{font-family:monospace;font-size:.85rem;color:#cbd5e1;flex:1}
.summary{font-size:.85rem;color:#94a3b8}
.endpoint-body{padding:0 20px;max-height:0;overflow:hidden;transition:all .3s ease}
.endpoint.open .endpoint-body{padding:16px 20px;max-height:2000px}
.desc{color:#94a3b8;font-size:.85rem;margin-bottom:12px}
.params h4,.body h4,.auth h4{color:#f1f5f9;font-size:.8rem;text-transform:uppercase;margin-bottom:8px;letter-spacing:.5px}
table{width:100%;border-collapse:collapse;margin-bottom:16px}
th,td{text-align:left;padding:6px 10px;font-size:.8rem;border-bottom:1px solid #334155}
th{color:#94a3b8;font-weight:500}
td{color:#e2e8f0}
.badge{display:inline-block;padding:1px 6px;border-radius:3px;font-size:.65rem;font-weight:600}
.badge-req{background:#ef4444;color:#fff}
.badge-opt{background:#475569;color:#e2e8f0}
.auth-box{background:#1e293b;padding:12px 16px;border-radius:8px;margin-bottom:12px;font-size:.85rem}
.auth-box code{background:#334155;padding:2px 6px;border-radius:4px;font-size:.8rem;color:#818cf8}
</style>
</head>
<body>
<div class="container">
<h1><span>ZZZ</span> API</h1>
<p class="subtitle">v3.0.0 &mdash; Bearer Token (JWT) 鉴权</p>
<div id="endpoints"></div>
</div>
<script>
const spec=__SPEC__;
const tags={system:"系统",auth:"认证",user:"用户",learning:"学习",ai_chat:"AI 对话"};
const container=document.getElementById('endpoints');
Object.entries(spec.paths).forEach(([path,methods])=>{
    Object.entries(methods).forEach(([method,info])=>{
        const div=document.createElement('div');
        div.className='endpoint';
        const tagClass=info.tags?info.tags[0].replace(' ','_'):'';
        div.innerHTML=`
            <div class="endpoint-header" onclick="this.parentElement.classList.toggle('open')">
                <span class="tag tag-${method}">${method.toUpperCase()}</span>
                <span class="path">${path}</span>
                <span class="summary">${info.summary||''}</span>
            </div>
            <div class="endpoint-body">
                ${info.description?`<p class="desc">${info.description}</p>`:''}
                ${buildParams(info.parameters||[])}
                ${buildBody(info.requestBody)}
                ${buildAuth(info.security)}
                ${buildResponses(info.responses||{})}
            </div>`;
        container.appendChild(div);
    });
});
function buildParams(params){
    if(!params.length)return '';
    return `<div class="params"><h4>参数</h4><table><tr><th>名称</th><th>位置</th><th>必填</th><th>说明</th></tr>
    ${params.map(p=>`<tr><td><code>${p.name}</code></td><td>${p.in}</td><td><span class="badge badge-${p.required?'req':'opt'}">${p.required?'必填':'可选'}</span></td><td>${p.description||''}</td></tr>`).join('')}</table></div>`;
}
function buildBody(body){
    if(!body)return '';
    const props=body.content['application/json'].schema.properties;
    const req=body.content['application/json'].schema.required||[];
    return `<div class="body"><h4>请求体</h4><table><tr><th>字段</th><th>类型</th><th>必填</th><th>说明</th></tr>
    ${Object.entries(props).map(([k,v])=>`<tr><td><code>${k}</code></td><td>${v.type}</td><td><span class="badge badge-${req.includes(k)?'req':'opt'}">${req.includes(k)?'必填':'可选'}</span></td><td>${v.description||''}</td></tr>`).join('')}</table></div>`;
}
function buildAuth(security){
    if(!security)return '<div class="auth"><div class="auth-box">无需认证</div></div>';
    return '<div class="auth"><div class="auth-box">🔑 需要认证：Header 中携带 <code>Authorization: Bearer &lt;token&gt;</code></div></div>';
}
function buildResponses(responses){
    if(!Object.keys(responses).length)return '';
    return `<div><h4 style="color:#f1f5f9;font-size:.8rem;text-transform:uppercase;margin-bottom:8px;letter-spacing:.5px">响应</h4><table><tr><th>状态码</th><th>说明</th></tr>
    ${Object.entries(responses).map(([code,info])=>`<tr><td><code>${code}</code></td><td>${info.description||''}</td></tr>`).join('')}</table></div>`;
}
</script>
</body>
</html>"""


@app.route('/api/docs')
def api_docs():
    """API 文档页面"""
    html = DOCS_HTML.replace('__SPEC__', json.dumps(OPENAPI_SPEC, ensure_ascii=False))
    return html, 200, {'Content-Type': 'text/html; charset=utf-8'}


@app.route('/api/openapi.json')
def api_openapi():
    """OpenAPI JSON 规范"""
    return jsonify(OPENAPI_SPEC)

@app.route('/')
def index():
    resp = make_response(send_file(Path(__file__).parent / 'index.html'))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


@app.route('/api/health')
def api_health():
    # Check database connection
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.close()
        conn.close()
        db_status = "ok"
    except Exception as e:
        log.error("Health check DB error: %s", e)
        db_status = "error"

    uptime = time.time() - START_TIME
    hours, remainder = divmod(int(uptime), 3600)
    minutes, seconds = divmod(remainder, 60)

    return jsonify({
        "status": "ok",
        "version": "3.0.0",
        "time": datetime.now(timezone.utc).isoformat(),
        "uptime": f"{hours}h {minutes}m {seconds}s",
        "db": db_status
    })


@app.route('/api/register', methods=['POST'])
@limiter.limit("10 per minute")
def api_register():
    body = request.get_json(force=True)
    username = sanitize_input(body.get('username', ''), 50)
    password = sanitize_input(body.get('password', ''), 50)
    nickname = sanitize_input(body.get('nickname', ''), 50) or None

    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400

    success, result = create_user(username, password, nickname)
    if not success:
        return jsonify({"error": result}), 400

    # Auto-login after registration (no need to call authenticate_user again)
    token = generate_token(result)

    return jsonify({
        "token": token,
        "user": {
            "id": result,
            "username": html_escape(username),
            "nickname": html_escape(nickname or username),
        },
    })


@app.route('/api/login', methods=['POST'])
@limiter.limit("10 per minute")
def api_login():
    body = request.get_json(force=True)
    username = sanitize_input(body.get('username', ''), 50)
    password = sanitize_input(body.get('password', ''), 50)
    remember = body.get('remember', False)

    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400

    user_id, user_info_or_err = authenticate_user(username, password)
    if not user_id:
        return jsonify({"error": user_info_or_err}), 401

    token = generate_token(user_id, remember=remember)
    log.info("User logged in: %s", username)

    return jsonify({
        "token": token,
        "user": {
            "id": user_id,
            "username": html_escape(user_info_or_err['username']),
            "nickname": html_escape(user_info_or_err['nickname']),
        },
    })


# ============ Protected Routes (login required) ============

@app.route('/api/profile')
@login_required
def api_profile():
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    
    cur.execute(
        "SELECT id, username, nickname, created_at FROM users WHERE id = %s",
        (request.user_id,)
    )
    user_info = cur.fetchone()
    cur.close()
    conn.close()
    
    if user_info:
        return jsonify({
            "id": user_info['id'],
            "username": html_escape(user_info['username']),
            "nickname": html_escape(user_info['nickname']),
            "created_at": user_info['created_at'].isoformat() if user_info['created_at'] else '',
        })
    return jsonify({
        "id": request.user_id,
        "username": "",
        "nickname": "",
        "created_at": "",
    })


@app.route('/api/profile', methods=['PUT'])
@login_required
def api_update_profile():
    body = request.get_json(force=True)
    nickname = sanitize_input(body.get('nickname', ''), 30)

    if not nickname or len(nickname) > 30:
        return jsonify({"error": "昵称不能为空且不超过 30 个字符"}), 400

    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.execute(
        "UPDATE users SET nickname = %s WHERE id = %s",
        (nickname, request.user_id)
    )
    
    conn.commit()
    cur.close()
    conn.close()

    return jsonify({"message": "昵称已更新"})


@app.route('/api/change-password', methods=['POST'])
@login_required
def api_change_password():
    body = request.get_json(force=True)
    old_password = sanitize_input(body.get('old_password', ''), 50)
    new_password = sanitize_input(body.get('new_password', ''), 50)

    if not old_password or not new_password:
        return jsonify({"error": "旧密码和新密码不能为空"}), 400

    ok, err = validate_password(new_password)
    if not ok:
        return jsonify({"error": err}), 400

    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)
    
    cur.execute("SELECT password_hash FROM users WHERE id = %s", (request.user_id,))
    row = cur.fetchone()
    
    if not row or not check_password(old_password, row['password_hash']):
        cur.close()
        conn.close()
        return jsonify({"error": "旧密码错误"}), 400

    cur.execute(
        "UPDATE users SET password_hash = %s WHERE id = %s",
        (hash_password(new_password), request.user_id)
    )
    
    conn.commit()
    cur.close()
    conn.close()
    log.info("User %s changed password", request.user_id)

    return jsonify({"message": "密码已修改"})


@app.route('/api/state')
@login_required
def api_state():
    return jsonify(load_state(request.user_id))


@app.route('/api/dates')
@login_required
def api_dates():
    return jsonify({"dates": get_all_dates(request.user_id)})


@app.route('/api/conversation')
@login_required
def api_conversation():
    date = request.args.get('date', get_today_key())
    date = sanitize_input(date, 10)
    return jsonify(load_conversation(request.user_id, date))


@app.route('/api/chat', methods=['POST'])
@login_required
@limiter.limit("30 per minute")
def api_chat():
    uid = request.user_id
    body = request.get_json(force=True)
    user_msg = sanitize_input(body.get('message', ''), 5000)
    date_key = sanitize_input(body.get('date', get_today_key()), 10)

    if not user_msg:
        return jsonify({"error": "Empty message"}), 400

    log.info("POST /api/chat [%s]: %s", uid, user_msg[:50])

    state = load_state(uid)
    conv = load_conversation(uid, date_key)

    ai_reply, related, tags = chat_with_context(user_msg, conv, state)

    conv["messages"].append({"role": "user", "content": user_msg})
    conv["messages"].append({"role": "assistant", "content": ai_reply})
    if related:
        conv["messages"].append({"role": "system", "content": f"__RELATED__:{json.dumps(related, ensure_ascii=False)}"})
    save_conversation(uid, conv, date_key)

    # Update streak and profile from extracted tags
    streak = update_streak(uid)
    if tags:
        profile = ensure_profile(uid)
        updated = False
        new_interests = tags.get('interests', [])
        if new_interests and isinstance(new_interests, list):
            current = set(profile.get('interests', []))
            for interest in new_interests:
                current.add(interest)
            # Keep top 15 interests to prevent unbounded growth
            interests_list = list(current)[-15:]
            if interests_list != profile.get('interests', []):
                profile['interests'] = interests_list
                updated = True

        new_difficulty = tags.get('difficulty')
        if new_difficulty in ('beginner', 'intermediate', 'advanced'):
            if new_difficulty != profile.get('difficulty'):
                profile['difficulty'] = new_difficulty
                updated = True

        if updated:
            save_profile(uid, profile)

    resp = {"reply": ai_reply, "streak": streak}
    if related:
        resp["related"] = related
    return jsonify(resp)


@app.route('/api/push', methods=['POST'])
@login_required
@limiter.limit("5 per day")
def api_push():
    uid = request.user_id
    log.info("POST /api/push [%s]", uid)
    state = load_state(uid)
    conv = load_conversation(uid)
    profile = ensure_profile(uid)

    if conv.get("pushed"):
        push_msg = None
        for msg in conv.get("messages", []):
            if msg.get("is_push"):
                try:
                    push_msg = json.loads(msg.get("content", "{}"))
                except (json.JSONDecodeError, TypeError):
                    pass
                break
        return jsonify({
            "already_pushed": True,
            "push": push_msg,
            "conversation": conv,
        })

    # Use personalized recommendation if user has interests, else fall back
    use_personalized = profile.get('onboarding_done', False) and len(profile.get('interests', [])) > 0
    if use_personalized:
        push_data = generate_personalized_push(uid, state)
    else:
        push_data = generate_daily_push(state)

    if push_data.get("cards"):
        state["total_days"] = state.get("total_days", 0) + 1
        for card in push_data["cards"]:
            state["completed_topics"].append(card.get("title", ""))
            state["history"].append({
                "date": get_today_key(),
                "category": card.get("category", ""),
                "title": card.get("title", ""),
                "summary": card.get("summary", ""),
                "detail": card.get("detail", {}),
            })
            # Update topics_seen in profile
            topics_seen = profile.get('topics_seen', [])
            if card.get("title") and card["title"] not in topics_seen:
                topics_seen.append(card["title"])
            if card.get("category"):
                # Also track category-level interest
                interests = profile.get('interests', [])
                if card["category"] not in interests and len(interests) < 15:
                    interests.append(card["category"])
                    profile['interests'] = interests

        profile['topics_seen'] = topics_seen
        profile['streak_days'] = update_streak(uid, profile)
        save_profile(uid, profile)

        cat, _, _ = get_current_focus(state)
        completed = set(state["completed_topics"])
        all_topics = set(LEARNING_PATH.get(cat, []))
        covered = sum(1 for t in all_topics if any(t in ct or ct in t for ct in completed))
        if covered >= len(all_topics) * 0.6:
            state["current_category_index"] = (state.get("current_category_index", 0) + 1) % len(LEARNING_ORDER)

        if len(state["history"]) > 270:
            state["history"] = state["history"][-270:]

        save_state(uid, state)

    conv["pushed"] = True
    conv["messages"].append({
        "role": "assistant",
        "content": json.dumps(push_data, ensure_ascii=False),
        "is_push": True,
    })
    save_conversation(uid, conv)

    return jsonify({
        "push": push_data,
        "state": state,
    })


@app.route('/api/explore/<path:topic>', methods=['GET'])
@login_required
def api_explore(topic):
    uid = request.user_id
    topic = sanitize_input(topic, 200)
    state = load_state(uid)
    conv = load_conversation(uid)

    explore_prompt = f"""用户对「{topic}」这个话题感兴趣，想深入了解。

请生成一张延伸知识卡片，帮助用户延伸探索。格式：
```json
{{
  "type": "explore",
  "card": {{
    "category": "分类",
    "title": "标题",
    "summary": "摘要",
    "detail": {{
      "analogy": "类比",
      "example": "例子",
      "deep_dive": "深入讲解，300字左右"
    }},
    "related": ["关联话题1", "关联话题2"]
  }}
}}
```

要求：
- 内容要与「{topic}」直接相关但不是简单重复
- 可以从不同角度切入（比如从应用场景、底层原理、发展历史等）
- deep_dive 要有实质内容"""

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": explore_prompt},
    ]

    raw = call_ai(messages, temperature=0.7, max_tokens=2000)

    try:
        if "```json" in raw:
            raw = raw.split("```json")[1].split("```")[0].strip()
        elif "```" in raw:
            raw = raw.split("```")[1].split("```")[0].strip()
        data = json.loads(raw)
    except (json.JSONDecodeError, AttributeError):
        data = {"type": "explore", "raw": raw}

    conv["messages"].append({
        "role": "assistant",
        "content": json.dumps(data, ensure_ascii=False),
        "is_explore": True,
    })
    save_conversation(uid, conv)

    return jsonify(data)


@app.route('/api/quick-card', methods=['POST'])
@login_required
@limiter.limit("20 per minute")
def api_quick_card():
    """Generate a single knowledge card on demand. No daily limit, uses recommendation engine."""
    uid = request.user_id
    log.info("POST /api/quick-card [%s]", uid)
    state = load_state(uid)
    profile = ensure_profile(uid)

    # Use recommendation engine to pick a topic, fallback to current focus
    if profile.get('onboarding_done', False) and profile.get('interests'):
        recs = recommend_topics(uid, state, count=1)
        if recs:
            topic = recs[0]['topic']
            category = recs[0]['category']
        else:
            category, topic, _ = get_current_focus(state)
    else:
        category, topic, _ = get_current_focus(state)

    recent_titles = [h["title"] for h in state.get("history", [])][-10:]

    user_prompt = f"""请为用户生成 1 张知识卡片。

## 用户画像
- 兴趣方向：{', '.join(profile.get('interests', [])) or '待探索'}
- 偏好难度：{profile.get('difficulty', 'intermediate')}
- 已学过的：{', '.join(recent_titles) if recent_titles else '无'}

## 建议主题
- 分类：{category}
- 主题：{topic}

## 要求
- 按上面的 JSON 格式输出，type 为 "daily_push"，cards 数组只有 1 张
- 优先围绕建议主题，可以适当调整措辞
- 卡片要有 analogy、example 和 deep_dive
- deep_dive 是比 summary 更深入但不会太长的内容，200字左右
- related 字段提供 2-3 个关联话题供用户延伸探索
- 根据用户偏好难度调整内容深度
- 避免与已学过的内容重复"""

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    raw = call_ai(messages, temperature=0.8, max_tokens=2000)

    try:
        if "```json" in raw:
            raw = raw.split("```json")[1].split("```")[0].strip()
        elif "```" in raw:
            raw = raw.split("```")[1].split("```")[0].strip()
        data = json.loads(raw)
    except (json.JSONDecodeError, AttributeError):
        data = {"type": "daily_push", "cards": [], "raw": raw}

    # Update learning state (but don't mark as daily push)
    cards = data.get("cards", [])
    if cards:
        card = cards[0]
        state["history"].append({
            "date": get_today_key(),
            "category": card.get("category", category),
            "title": card.get("title", ""),
            "summary": card.get("summary", ""),
            "detail": card.get("detail", {}),
        })
        if len(state["history"]) > 270:
            state["history"] = state["history"][-270:]

        # Update topics_seen
        topics_seen = profile.get('topics_seen', [])
        if card.get("title") and card["title"] not in topics_seen:
            topics_seen.append(card["title"])
        profile['topics_seen'] = topics_seen

        # Update streak
        profile['streak_days'] = update_streak(uid, profile)
        save_profile(uid, profile)
        save_state(uid, state)

        # Save to conversation as a non-push card
        conv = load_conversation(uid)
        conv["messages"].append({
            "role": "assistant",
            "content": json.dumps(data, ensure_ascii=False),
            "is_quick_card": True,
        })
        save_conversation(uid, conv)

    return jsonify({"card": data})


@app.route('/api/feedback', methods=['POST'])
@login_required
def api_feedback():
    """Record user feedback on a card (liked/skipped/wrong). Updates profile."""
    uid = request.user_id
    body = request.get_json(force=True)
    card_title = sanitize_input(body.get('title', ''), 200)
    action = sanitize_input(body.get('action', ''), 20)
    category = sanitize_input(body.get('category', ''), 100)

    if not card_title or action not in ('liked', 'skipped', 'wrong'):
        return jsonify({"error": "Invalid feedback parameters"}), 400

    profile = ensure_profile(uid)
    feedback = profile.get('feedback', {"liked": [], "skipped": [], "wrong": []})

    # Add to feedback list (avoid duplicates, keep last 50)
    if card_title not in feedback[action]:
        feedback[action].append(card_title)
    feedback[action] = feedback[action][-50:]

    profile['feedback'] = feedback

    # Update weaknesses based on "wrong" feedback
    if action == 'wrong' and category:
        weaknesses = profile.get('weaknesses', [])
        if category not in weaknesses:
            weaknesses.append(category)
            weaknesses = weaknesses[-10:]  # Keep top 10
            profile['weaknesses'] = weaknesses

    # Update mastered based on "liked" feedback (3 likes = consider mastered)
    if action == 'liked' and category:
        liked_in_cat = [t for t in feedback.get('liked', [])
                        if t in LEARNING_PATH.get(category, [])]
        if len(liked_in_cat) >= 3:
            mastered = profile.get('mastered', [])
            for t in liked_in_cat:
                if t not in mastered:
                    mastered.append(t)
            profile['mastered'] = mastered[-30:]

    save_profile(uid, profile)
    log.info("Feedback [%s]: %s → %s", uid, action, card_title[:30])

    return jsonify({"message": "ok", "streak": profile.get('streak_days', 0)})


@app.route('/api/profile/learning')
@login_required
def api_learning_profile():
    """Get user's learning profile (interests, streak, etc.)"""
    uid = request.user_id
    profile = ensure_profile(uid)
    resp = jsonify({
        "interests": profile.get('interests', []),
        "difficulty": profile.get('difficulty', 'intermediate'),
        "weaknesses": profile.get('weaknesses', []),
        "streak_days": profile.get('streak_days', 0),
        "last_active_date": str(profile.get('last_active_date', '')),
        "topics_seen_count": len(profile.get('topics_seen', [])),
        "mastered_count": len(profile.get('mastered', [])),
        "onboarding_done": profile.get('onboarding_done', False),
        "feedback_summary": {
            "liked": len(profile.get('feedback', {}).get('liked', [])),
            "skipped": len(profile.get('feedback', {}).get('skipped', [])),
            "wrong": len(profile.get('feedback', {}).get('wrong', [])),
        }
    })
    # Force no-cache for this dynamic endpoint
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


@app.route('/api/onboarding', methods=['POST'])
@login_required
def api_onboarding():
    """Complete onboarding: save initial interests from chat."""
    uid = request.user_id
    body = request.get_json(force=True)
    interests = body.get('interests', [])
    difficulty = body.get('difficulty', 'intermediate')

    if not isinstance(interests, list) or not interests:
        return jsonify({"error": "请选择至少一个感兴趣的方向"}), 400
    if difficulty not in ('beginner', 'intermediate', 'advanced'):
        difficulty = 'intermediate'

    profile = ensure_profile(uid)
    profile['interests'] = interests[:15]
    profile['difficulty'] = difficulty
    profile['onboarding_done'] = True
    profile['streak_days'] = 1
    profile['last_active_date'] = datetime.now().strftime('%Y-%m-%d')
    save_profile(uid, profile)

    log.info("Onboarding complete [%s]: interests=%s", uid, interests)

    return jsonify({"message": "onboarding done", "profile": {
        "interests": profile['interests'],
        "difficulty": profile['difficulty'],
    }})


# ============ Error Handlers ============

@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(500)
def server_error(e):
    import traceback as tb
    log.error("Internal server error: %s\n%s", str(e), tb.format_exc())
    return jsonify({"error": "服务器内部错误"}), 500


@app.errorhandler(429)
def rate_limit_exceeded(e):
    return jsonify({"error": "请求过于频繁，请稍后再试", "code": "rate_limit_exceeded"}), 429


# ============ Main ============

if __name__ == "__main__":
    # Initialize database
    init_db()
    
    print("=" * 50)
    print("  ZZZ — AI 个人助理 (v3)")
    print(f"  PostgreSQL: {DB_HOST}:{DB_PORT}/{DB_NAME}")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"  http://localhost:{PORT}")
    print("=" * 50)
    log.info("Starting server on port %d", PORT)
    app.run(host='0.0.0.0', port=PORT, debug=False)
