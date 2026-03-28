"""
小 K — AI 个人助理 (Flask)
多用户版本：JWT 鉴权 + bcrypt 密码 + 用户数据隔离
"""

import json
import os
import uuid
import time
import logging
import re
import secrets
import requests as http_requests
from datetime import datetime, timedelta, timezone
from pathlib import Path
from functools import wraps

import bcrypt
import jwt
from flask import Flask, jsonify, request, send_file

# ============ Logging ============
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S',
)
log = logging.getLogger('xiaok')

# Load .env
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / '.env')
except ImportError:
    pass

# ============ App Setup ============
app = Flask(__name__)

API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
API_URL = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
PORT = 8899

# JWT config
JWT_SECRET = os.environ.get('JWT_SECRET', '')
if not JWT_SECRET:
    JWT_SECRET = secrets.token_hex(32)
    log.info("Generated new JWT secret (set JWT_SECRET in .env to persist)")
JWT_ALGORITHM = 'HS256'
JWT_EXPIRE_DAYS = 7      # default token expiry
JWT_REMEMBER_DAYS = 30   # "remember me" expiry

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / 'data'
DATA_DIR.mkdir(exist_ok=True)
USERS_DIR = DATA_DIR / 'users'
USERS_DIR.mkdir(exist_ok=True)
USERS_DB = DATA_DIR / 'users.json'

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
SYSTEM_PROMPT = """你是"小 K"，一个 AI 个人助理。你当前的主要技能是帮助用户学习计算机基础知识。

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

## 学习进度信息
系统会在每次对话时附上用户的学习进度，请根据进度调整内容难度和方向。但这些信息仅供参考，不要在回复中主动提及进度相关内容。"""


# ============ User Management ============

def load_users_db():
    """Load users database"""
    if USERS_DB.exists():
        try:
            return json.loads(USERS_DB.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, IOError):
            pass
    return {}


def save_users_db(db):
    USERS_DB.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding='utf-8')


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

    db = load_users_db()

    # Check uniqueness (case-insensitive)
    for uid, u in db.items():
        if u['username'].lower() == username.lower():
            return False, "用户名已被注册"

    user_id = f"u_{secrets.token_hex(8)}"
    hashed = hash_password(password)

    db[user_id] = {
        'username': username,
        'nickname': nickname or username,
        'password_hash': hashed,
        'created_at': datetime.now(timezone.utc).isoformat(),
    }

    # Create user data directory
    user_dir = USERS_DIR / user_id
    user_dir.mkdir(exist_ok=True)
    (user_dir / 'conversations').mkdir(exist_ok=True)

    save_users_db(db)
    log.info("User created: %s (%s)", username, user_id)
    return True, user_id


def authenticate_user(username, password):
    """Authenticate user. Returns (user_id, user_info) or (None, error_msg)"""
    db = load_users_db()

    target_uid = None
    for uid, u in db.items():
        if u['username'].lower() == username.lower():
            target_uid = uid
            break

    if not target_uid:
        return None, "用户名或密码错误"

    user_info = db[target_uid]
    if not check_password(password, user_info['password_hash']):
        return None, "用户名或密码错误"

    return target_uid, user_info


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

def get_user_dir(user_id):
    """Get user's data directory"""
    d = USERS_DIR / user_id
    d.mkdir(exist_ok=True)
    (d / 'conversations').mkdir(exist_ok=True)
    return d


def load_state(user_id):
    state_file = get_user_dir(user_id) / 'learning-state.json'
    if state_file.exists():
        try:
            return json.loads(state_file.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, IOError):
            pass
    return {"completed_topics": [], "current_category_index": 0, "history": [], "total_days": 0}


def save_state(user_id, state):
    state_file = get_user_dir(user_id) / 'learning-state.json'
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def get_today_key():
    return datetime.now().strftime('%Y-%m-%d')


def load_conversation(user_id, date_key=None):
    if date_key is None:
        date_key = get_today_key()
    conv_file = get_user_dir(user_id) / 'conversations' / f'{date_key}.json'
    if conv_file.exists():
        try:
            return json.loads(conv_file.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, IOError):
            pass
    return {"date": date_key, "messages": [], "pushed": False}


def save_conversation(user_id, conv, date_key=None):
    if date_key is None:
        date_key = conv.get("date", get_today_key())
    conv_file = get_user_dir(user_id) / 'conversations' / f'{date_key}.json'
    conv_file.write_text(json.dumps(conv, ensure_ascii=False, indent=2), encoding='utf-8')


def get_all_dates(user_id):
    conv_dir = get_user_dir(user_id) / 'conversations'
    dates = []
    for f in sorted(conv_dir.glob('*.json'), reverse=True):
        dates.append(f.stem)
    return dates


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
    """Chat with learning context"""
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
            messages.append({
                "role": msg["role"],
                "content": msg.get("content", ""),
            })

    messages.append({"role": "user", "content": user_message})
    ai_response = call_ai(messages, temperature=0.7, max_tokens=1500)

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

    return ai_response, related_topics


# ============ Public Routes (no auth) ============

@app.after_request
def add_cors(response):
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    return response


@app.route('/')
def index():
    return send_file(BASE_DIR / 'index.html')


@app.route('/api/health')
def api_health():
    return jsonify({"status": "ok", "time": datetime.now(timezone.utc).isoformat()})


@app.route('/api/register', methods=['POST'])
def api_register():
    body = request.get_json(force=True)
    username = (body.get('username') or '').strip()
    password = (body.get('password') or '').strip()
    nickname = (body.get('nickname') or '').strip() or None

    if not username or not password:
        return jsonify({"error": "用户名和密码不能为空"}), 400

    success, result = create_user(username, password, nickname)
    if not success:
        return jsonify({"error": result}), 400

    # Auto-login after registration
    token = generate_token(result)
    db = load_users_db()
    user_info = db[result]

    return jsonify({
        "token": token,
        "user": {
            "id": result,
            "username": user_info['username'],
            "nickname": user_info['nickname'],
        },
    })


@app.route('/api/login', methods=['POST'])
def api_login():
    body = request.get_json(force=True)
    username = (body.get('username') or '').strip()
    password = (body.get('password') or '').strip()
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
            "username": user_info_or_err['username'],
            "nickname": user_info_or_err['nickname'],
        },
    })


# ============ Protected Routes (login required) ============

@app.route('/api/profile')
@login_required
def api_profile():
    db = load_users_db()
    user_info = db.get(request.user_id, {})
    return jsonify({
        "id": request.user_id,
        "username": user_info.get('username', ''),
        "nickname": user_info.get('nickname', ''),
        "created_at": user_info.get('created_at', ''),
    })


@app.route('/api/profile', methods=['PUT'])
@login_required
def api_update_profile():
    body = request.get_json(force=True)
    nickname = (body.get('nickname') or '').strip()

    if not nickname or len(nickname) > 30:
        return jsonify({"error": "昵称不能为空且不超过 30 个字符"}), 400

    db = load_users_db()
    if request.user_id in db:
        db[request.user_id]['nickname'] = nickname
        save_users_db(db)

    return jsonify({"message": "昵称已更新"})


@app.route('/api/change-password', methods=['POST'])
@login_required
def api_change_password():
    body = request.get_json(force=True)
    old_password = (body.get('old_password') or '').strip()
    new_password = (body.get('new_password') or '').strip()

    if not old_password or not new_password:
        return jsonify({"error": "旧密码和新密码不能为空"}), 400

    ok, err = validate_password(new_password)
    if not ok:
        return jsonify({"error": err}), 400

    db = load_users_db()
    user_info = db.get(request.user_id, {})
    if not check_password(old_password, user_info.get('password_hash', '')):
        return jsonify({"error": "旧密码错误"}), 400

    db[request.user_id]['password_hash'] = hash_password(new_password)
    save_users_db(db)
    log.info("User %s changed password", user_info.get('username'))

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
    return jsonify(load_conversation(request.user_id, date))


@app.route('/api/chat', methods=['POST'])
@login_required
def api_chat():
    uid = request.user_id
    body = request.get_json(force=True)
    user_msg = body.get('message', '').strip()
    date_key = body.get('date', get_today_key())

    if not user_msg:
        return jsonify({"error": "Empty message"}), 400

    log.info("POST /api/chat [%s]: %s", uid, user_msg[:50])

    state = load_state(uid)
    conv = load_conversation(uid, date_key)

    ai_reply, related = chat_with_context(user_msg, conv, state)

    conv["messages"].append({"role": "user", "content": user_msg})
    conv["messages"].append({"role": "assistant", "content": ai_reply})
    if related:
        conv["messages"].append({"role": "system", "content": f"__RELATED__:{json.dumps(related, ensure_ascii=False)}"})
    save_conversation(uid, conv, date_key)

    resp = {"reply": ai_reply}
    if related:
        resp["related"] = related
    return jsonify(resp)


@app.route('/api/push', methods=['POST'])
@login_required
def api_push():
    uid = request.user_id
    log.info("POST /api/push [%s]", uid)
    state = load_state(uid)
    conv = load_conversation(uid)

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


@app.errorhandler(404)
def not_found(e):
    return jsonify({"error": "Not found"}), 404


@app.errorhandler(500)
def server_error(e):
    return jsonify({"error": str(e)}), 500


# ============ Main ============

if __name__ == "__main__":
    print("=" * 50)
    print("  小 K — AI 个人助理")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"  http://localhost:{PORT}")
    print("=" * 50)
    log.info("Starting server on port %d", PORT)
    app.run(host='0.0.0.0', port=PORT, debug=False)
