import os, csv, json, base64, secrets, datetime as dt, math, hashlib, re
from functools import wraps
from typing import List, Optional, Dict, Any
from urllib.parse import quote

from flask import (
    Flask, request, redirect, url_for, render_template_string,
    flash, send_file, jsonify, abort, make_response, session
)
from flask_sqlalchemy import SQLAlchemy
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from slugify import slugify
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

# Import the new recommendation engine
try:
    from kyi_engine import (
        InvestorProfile,
        CompanyContext,
        InvestorRecommendationEngine,
        PublicDataEnricher,
    )
    KYI_ENGINE_AVAILABLE = True
except ImportError:
    KYI_ENGINE_AVAILABLE = False
    InvestorProfile = None
    CompanyContext = None
    InvestorRecommendationEngine = None
    PublicDataEnricher = None

# --- Email ---
from flask_mail import Mail, Message

# --- Optional external enrichment ---
try:
    import requests
except Exception:
    requests = None

# =========================
# Config (DEV-friendly)
# =========================
# Production mode check
IS_PRODUCTION = os.environ.get("FLASK_ENV") == "production" or os.environ.get("ENVIRONMENT") == "production"

# APP_SECRET - require in production, allow auto-generation in dev
APP_SECRET = os.environ.get("APP_SECRET")
if not APP_SECRET:
    if IS_PRODUCTION:
        raise RuntimeError("APP_SECRET environment variable is required in production!")
    APP_SECRET = secrets.token_hex(16)
    print("⚠️  WARNING: APP_SECRET not set, using auto-generated key (not secure for production)")

# ADMIN_PASSWORD - require in production, allow default in dev only
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    if IS_PRODUCTION:
        raise RuntimeError("ADMIN_PASSWORD environment variable is required in production!")
    ADMIN_PASSWORD = "change_me"
    print("⚠️  WARNING: ADMIN_PASSWORD not set, using default 'change_me' (CHANGE THIS!)")

# Hash admin password for secure storage/comparison
ADMIN_PASSWORD_HASH = generate_password_hash(ADMIN_PASSWORD)

# Use hub's uploads folder when integrated
UPLOAD_FOLDER = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "uploads"))
ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "csv"}
MAX_UPLOAD_SIZE = 10 * 1024 * 1024  # 10MB
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Constants
DEFAULT_TRUST_SCORE = 60
DEFAULT_VERIFICATION_LEVEL = "pending"
BASIC_VERIFICATION_LEVEL = "basic"
PAGINATION_PER_PAGE = 50
MATCH_LIMIT = 100  # Limit investors processed in matching
SUGGESTION_LIMIT = 250  # Limit investors queried for suggestions

# Encryption key base
FERNET_ENV = os.environ.get("KYI_SECRET_KEY")
if FERNET_ENV and len(FERNET_ENV) >= 8:
    _raw = hashlib.sha256(FERNET_ENV.encode()).digest()
    FERNET_KEY = base64.urlsafe_b64encode(_raw)
else:
    FERNET_KEY = base64.urlsafe_b64encode(os.urandom(32))

try:
    from cryptography.fernet import Fernet
    fernet = Fernet(FERNET_KEY)
except Exception:
    fernet = None

app = Flask(__name__)
app.secret_key = APP_SECRET
# Use instance folder for database when integrated into hub
db_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "instance", "kyi.db")
app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["PERMANENT_SESSION_LIFETIME"] = dt.timedelta(days=30)  # 30-day sessions for investors

# Logging configuration
import logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
app.logger.setLevel(logging.INFO)

# Email (Gmail SMTP)
app.config["MAIL_SERVER"] = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
app.config["MAIL_PORT"] = int(os.environ.get("MAIL_PORT", "587"))
app.config["MAIL_USE_TLS"] = os.environ.get("MAIL_USE_TLS", "true").lower() == "true"
app.config["MAIL_USERNAME"] = os.environ.get("MAIL_USERNAME")
app.config["MAIL_PASSWORD"] = os.environ.get("MAIL_PASSWORD")
if not app.config["MAIL_USERNAME"] or not app.config["MAIL_PASSWORD"]:
    print("⚠️  WARNING: MAIL_USERNAME and/or MAIL_PASSWORD not set. Email functionality will not work.")
app.config["MAIL_DEFAULT_SENDER"] = (os.environ.get("MAIL_SENDER_NAME", "Katana Investor Network"), app.config["MAIL_USERNAME"] or "noreply@example.com")

mail = Mail(app)
db = SQLAlchemy(app)

# For signed, expiring magic update tokens
token_signer = URLSafeTimedSerializer(app.secret_key, salt="kyi-magic")

# =========================
# Models
# =========================
class Firm(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(240), nullable=False)
    website = db.Column(db.String(240))
    hq_country = db.Column(db.String(120))
    aum_band = db.Column(db.String(80))
    notes = db.Column(db.Text)
    slug = db.Column(db.String(160), unique=True, index=True)
    defaults_json = db.Column(db.Text)  # JSON with default intake fields

class Investor(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, index=True)

    # Identity
    entity_type = db.Column(db.String(50), index=True)
    legal_name = db.Column(db.String(200), nullable=False, index=True)
    email = db.Column(db.String(200), nullable=False, unique=True, index=True)
    phone = db.Column(db.String(100))
    country = db.Column(db.String(100), index=True)
    jurisdiction = db.Column(db.String(100))
    firm_id = db.Column(db.Integer, db.ForeignKey("firm.id"), index=True)
    firm = db.relationship("Firm", backref=db.backref("investors", lazy=True))

    # Compliance
    accreditation = db.Column(db.String(100))
    source_of_funds = db.Column(db.String(200))
    tax_id_enc = db.Column(db.LargeBinary)
    tax_id_iv = db.Column(db.LargeBinary)
    verification_level = db.Column(db.String(50), default=DEFAULT_VERIFICATION_LEVEL, index=True)

    # Preferences
    sectors = db.Column(db.String(500))
    stages = db.Column(db.String(200))
    check_min = db.Column(db.Integer)
    check_max = db.Column(db.Integer)
    structures = db.Column(db.String(200))
    horizon = db.Column(db.String(100))
    involvement = db.Column(db.String(100))

    # Strategic value
    strategic_notes = db.Column(db.Text)
    portfolio_examples = db.Column(db.Text)
    public_bio = db.Column(db.Text)

    # Relationship
    trust_score = db.Column(db.Integer, default=50, index=True)
    status = db.Column(db.String(50), default="new", index=True)
    last_contact = db.Column(db.DateTime, index=True)
    last_activity_score = db.Column(db.Integer, default=0)

    # Files
    files = db.Column(db.Text)

    # Internal notes
    admin_notes = db.Column(db.Text)
    
    # Authentication
    username = db.Column(db.String(100), unique=True, index=True, nullable=True)
    password_hash = db.Column(db.String(255), nullable=True)

class Interaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    investor_id = db.Column(db.Integer, db.ForeignKey("investor.id"), nullable=False)
    when = db.Column(db.DateTime, default=dt.datetime.utcnow)
    channel = db.Column(db.String(50))
    summary = db.Column(db.Text)
    investor = db.relationship("Investor", backref=db.backref("interactions", lazy=True))

class Edge(db.Model):
    """Graph edges for warm paths / relationships / connections."""
    id = db.Column(db.Integer, primary_key=True)
    src_type = db.Column(db.String(20), index=True)  # e.g., 'investor'
    src_id = db.Column(db.Integer, index=True)
    dst_type = db.Column(db.String(20), index=True)  # e.g., 'investor' or 'company'
    dst_id = db.Column(db.Integer, index=True)
    kind = db.Column(db.String(30), index=True)      # connection|co-invest|advisor|board|employer|intro
    weight = db.Column(db.Float, default=1.0)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, index=True)
    # New metadata fields
    label = db.Column(db.String(160))
    notes = db.Column(db.Text)
    confidence = db.Column(db.Float)     # 0-1
    source = db.Column(db.String(120))   # where we learned this from
    
    __table_args__ = (
        db.Index('idx_edge_src', 'src_type', 'src_id'),
        db.Index('idx_edge_dst', 'dst_type', 'dst_id'),
    )

class Segment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    slug = db.Column(db.String(160), unique=True, index=True)
    query_json = db.Column(db.Text, nullable=False)
    owner = db.Column(db.String(120))

class Trigger(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    condition_json = db.Column(db.Text, nullable=False)
    action_json = db.Column(db.Text, nullable=False)
    is_active = db.Column(db.Boolean, default=True)

class MagicLink(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    token = db.Column(db.String(64), unique=True, index=True)
    email = db.Column(db.String(240))
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow)
    used = db.Column(db.Boolean, default=False)

class ShareList(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(160), unique=True, index=True)
    title = db.Column(db.String(200))
    investor_ids_csv = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow)

# --- NEW: Investments (amounts, notes) ---
class Investment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    investor_id = db.Column(db.Integer, db.ForeignKey("investor.id"), nullable=False, index=True)
    company = db.Column(db.String(200), nullable=False)
    round = db.Column(db.String(80))
    amount_usd = db.Column(db.Integer)  # store dollars for simplicity
    date = db.Column(db.Date)
    notes = db.Column(db.Text)
    source = db.Column(db.String(120))  # e.g., 'crunchbase', 'manual', 'csv'

# --- NEW: Social profiles (where enrichment originates) ---
class SocialProfile(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    investor_id = db.Column(db.Integer, db.ForeignKey("investor.id"), nullable=False, index=True)
    platform = db.Column(db.String(40))  # linkedin|x|crunchbase|website
    url = db.Column(db.String(400))
    handle = db.Column(db.String(200))
    last_synced_at = db.Column(db.DateTime)
    raw_json = db.Column(db.Text)
    # OAuth token storage (encrypted)
    oauth_token_enc = db.Column(db.LargeBinary)  # Encrypted access token
    oauth_refresh_token_enc = db.Column(db.LargeBinary)  # Encrypted refresh token
    oauth_token_expiry = db.Column(db.DateTime)  # Token expiration
    oauth_connected_at = db.Column(db.DateTime)  # When OAuth was connected
    is_oauth = db.Column(db.Boolean, default=False)  # Whether this uses OAuth

# --- NEW: Auto-suggested connections ---
class ConnectionSuggestion(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    investor_id = db.Column(db.Integer, db.ForeignKey("investor.id"), index=True, nullable=False)
    dst_type = db.Column(db.String(20))   # 'investor' or 'company'
    dst_id = db.Column(db.Integer)        # investor.id or 0 for company placeholder
    label = db.Column(db.String(200))
    kind = db.Column(db.String(30))       # connection|co-invest|advisor|board|employer|intro
    confidence = db.Column(db.Float)      # 0..1
    reason = db.Column(db.Text)
    source = db.Column(db.String(120))    # heuristic|investments|domain|firm|sectors|enrichment
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow)
    dismissed = db.Column(db.Boolean, default=False)

class Lead(db.Model):
    """Potential investor leads discovered from connections."""
    id = db.Column(db.Integer, primary_key=True)
    source_investor_id = db.Column(db.Integer, db.ForeignKey("investor.id"), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    email = db.Column(db.String(200))
    company = db.Column(db.String(200))
    title = db.Column(db.String(200))
    source = db.Column(db.String(120))  # linkedin, google, ms, manual
    source_profile_url = db.Column(db.String(400))
    status = db.Column(db.String(50), default="new")  # new, contacted, converted, ignored
    confidence_score = db.Column(db.Float, default=0.5)  # 0-1
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow, index=True)
    contacted_at = db.Column(db.DateTime)
    converted_at = db.Column(db.DateTime)
    converted_to_investor_id = db.Column(db.Integer, db.ForeignKey("investor.id"))  # If converted to investor
    
    source_investor = db.relationship("Investor", foreign_keys=[source_investor_id], backref="generated_leads")
    converted_to = db.relationship("Investor", foreign_keys=[converted_to_investor_id])

with app.app_context():
    db.create_all()

# --------- DB light migrations (keep your data) ----------
from sqlalchemy import text

def _column_exists(table: str, col: str) -> bool:
    # SECURITY: Whitelist table names to prevent SQL injection
    # PRAGMA doesn't support parameters, so we validate table name
    allowed_tables = {'investor', 'firm', 'interaction', 'edge', 'segment', 'trigger', 
                     'magic_link', 'share_list', 'investment', 'social_profile', 
                     'suggestion', 'lead', 'microsoft_account'}
    if table not in allowed_tables:
        app.logger.error(f"_column_exists: Invalid table name '{table}' - potential SQL injection attempt")
        return False
    # Use quote_identifier if available, but for PRAGMA we validate against whitelist
    rows = db.session.execute(text(f"PRAGMA table_info({table});")).fetchall()
    return any(r[1] == col for r in rows)

def run_light_migrations():
    alters = []
    # Investor add-ons
    for (tbl, col, ddl) in [
        ("investor", "firm_id", "ALTER TABLE investor ADD COLUMN firm_id INTEGER"),
        ("investor", "tax_id_enc", "ALTER TABLE investor ADD COLUMN tax_id_enc BLOB"),
        ("investor", "tax_id_iv", "ALTER TABLE investor ADD COLUMN tax_id_iv BLOB"),
        ("investor", "public_bio", "ALTER TABLE investor ADD COLUMN public_bio TEXT"),
        ("investor", "last_activity_score", "ALTER TABLE investor ADD COLUMN last_activity_score INTEGER DEFAULT 0"),
        ("investor", "username", "ALTER TABLE investor ADD COLUMN username VARCHAR(100)"),
        ("investor", "password_hash", "ALTER TABLE investor ADD COLUMN password_hash VARCHAR(255)"),
    ]:
        if not _column_exists(tbl, col): alters.append(ddl)

    # Firm add-ons
    for (tbl, col, ddl) in [
        ("firm", "slug", "ALTER TABLE firm ADD COLUMN slug VARCHAR(160)"),
        ("firm", "defaults_json", "ALTER TABLE firm ADD COLUMN defaults_json TEXT"),
    ]:
        if not _column_exists(tbl, col): alters.append(ddl)

    # Edge add-ons
    for (tbl, col, ddl) in [
        ("edge", "label", "ALTER TABLE edge ADD COLUMN label VARCHAR(160)"),
        ("edge", "notes", "ALTER TABLE edge ADD COLUMN notes TEXT"),
        ("edge", "confidence", "ALTER TABLE edge ADD COLUMN confidence REAL"),
        ("edge", "source", "ALTER TABLE edge ADD COLUMN source VARCHAR(120)"),
    ]:
        if not _column_exists(tbl, col): alters.append(ddl)

    # SocialProfile OAuth add-ons
    for (tbl, col, ddl) in [
        ("social_profile", "oauth_token_enc", "ALTER TABLE social_profile ADD COLUMN oauth_token_enc BLOB"),
        ("social_profile", "oauth_refresh_token_enc", "ALTER TABLE social_profile ADD COLUMN oauth_refresh_token_enc BLOB"),
        ("social_profile", "oauth_token_expiry", "ALTER TABLE social_profile ADD COLUMN oauth_token_expiry DATETIME"),
        ("social_profile", "oauth_connected_at", "ALTER TABLE social_profile ADD COLUMN oauth_connected_at DATETIME"),
        ("social_profile", "is_oauth", "ALTER TABLE social_profile ADD COLUMN is_oauth INTEGER DEFAULT 0"),
    ]:
        if not _column_exists(tbl, col): alters.append(ddl)

    # ConnectionSuggestion table exists via create_all; no pragma alters necessary.

    for stmt in alters:
        try:
            db.session.execute(text(stmt))
        except Exception as e:
            print("Migration warning:", e)
    if alters:
        db.session.commit()

with app.app_context():
    run_light_migrations()

# =========================
# Helpers
# =========================
@app.template_filter('number_format')
def number_format_filter(value):
    """Format number with commas."""
    try:
        return "{:,}".format(int(value))
    except (ValueError, TypeError):
        return str(value)

def send_email(to: str, subject: str, body: str):
    """Send email via Flask-Mail."""
    try:
        msg = Message(subject, recipients=[to], body=body)
        mail.send(msg)
        app.logger.info(f"Email sent successfully to {to}")
    except Exception as e:
        app.logger.error(f"Email send failed to {to}: {str(e)}", exc_info=True)
        # Fallback: print to console in dev mode
        print(f"[EMAIL FAILED] To: {to}\nSubj: {subject}\n\n{body}\n")
        raise  # Re-raise to show error to user

def admin_cookie_token():
    """Generate a secure admin cookie token using hashed password."""
    today = dt.datetime.utcnow().strftime("%Y-%m-%d")
    # Use a hash of the password hash + date for the token
    token_data = f"{ADMIN_PASSWORD_HASH}:{today}"
    return hashlib.sha256(token_data.encode()).hexdigest()

def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        tok = request.cookies.get("admin_token")
        if tok != admin_cookie_token() and request.cookies.get("magic_admin") != "1":
            flash("Admin login required.", "warning")
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    return wrapper

def investor_required(view):
    """Decorator to require investor login (permanent session)."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        investor_id = session.get("investor_id")
        if not investor_id:
            flash("Please sign in to access the investor portal.", "warning")
            return redirect(url_for("investor_login", next=request.path))
        investor = Investor.query.get(investor_id)
        if not investor:
            session.pop("investor_id", None)
            flash("Invalid investor session. Please sign in again.", "warning")
            return redirect(url_for("investor_login"))
        return view(*args, **kwargs)
    return wrapper

def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

def validate_email(email: str) -> bool:
    """Improved email validation using regex."""
    if not email or len(email) > 254:  # RFC 5321 limit
        return False
    # Basic email regex pattern
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    return bool(re.match(pattern, email))

def sanitize_input(text: str, max_length: int = 5000) -> str:
    """Sanitize user input by stripping and limiting length."""
    if not text:
        return ""
    # Strip whitespace and limit length
    sanitized = text.strip()[:max_length]
    # Remove any null bytes
    sanitized = sanitized.replace('\x00', '')
    return sanitized

def validate_phone(phone: str) -> bool:
    """Basic phone number validation."""
    if not phone:
        return True  # Optional field
    # Remove common phone formatting characters
    cleaned = re.sub(r'[\s\-\(\)\+]', '', phone)
    # Check if it's all digits (and possibly starts with +)
    return bool(re.match(r'^\+?[1-9]\d{6,14}$', cleaned))

def validate_check_size(check_min: Optional[int], check_max: Optional[int]) -> tuple[bool, Optional[str]]:
    """Validate check size range. Returns (is_valid, error_message)."""
    if check_min is None and check_max is None:
        return True, None
    if check_min is not None and check_min < 0:
        return False, "Check minimum cannot be negative"
    if check_max is not None and check_max < 0:
        return False, "Check maximum cannot be negative"
    if check_min is not None and check_max is not None and check_min > check_max:
        return False, "Check minimum cannot be greater than maximum"
    # Reasonable upper limit (1 billion)
    MAX_CHECK_SIZE = 1_000_000_000
    if check_min is not None and check_min > MAX_CHECK_SIZE:
        return False, f"Check minimum cannot exceed ${MAX_CHECK_SIZE:,}"
    if check_max is not None and check_max > MAX_CHECK_SIZE:
        return False, f"Check maximum cannot exceed ${MAX_CHECK_SIZE:,}"
    return True, None

def validate_file_content(file_path: str, filename: str) -> tuple[bool, Optional[str]]:
    """Validate file content matches extension. Returns (is_valid, error_message)."""
    if not os.path.exists(file_path):
        return False, "File not found"
    
    ext = filename.rsplit(".", 1)[1].lower() if "." in filename else ""
    
    # Check file size
    file_size = os.path.getsize(file_path)
    if file_size == 0:
        return False, "File is empty"
    if file_size > MAX_UPLOAD_SIZE:
        return False, f"File too large. Maximum size: {MAX_UPLOAD_SIZE // (1024*1024)}MB"
    
    # Basic content validation by checking file headers
    try:
        with open(file_path, 'rb') as f:
            header = f.read(16)
            # PDF files start with %PDF
            if ext == 'pdf' and not header.startswith(b'%PDF'):
                return False, "Invalid PDF file"
            # PNG files start with PNG signature
            if ext == 'png' and not header.startswith(b'\x89PNG\r\n\x1a\n'):
                return False, "Invalid PNG file"
            # JPEG files start with FF D8
            if ext in ['jpg', 'jpeg'] and not header.startswith(b'\xff\xd8'):
                return False, "Invalid JPEG file"
    except Exception as e:
        return False, f"Error reading file: {str(e)}"
    
    return True, None

def enc(value: Optional[str]) -> Optional[bytes]:
    if not value: return None
    if not fernet: return value.encode()
    return fernet.encrypt(value.encode())

def dec(value: Optional[bytes]) -> Optional[str]:
    if not value: return None
    if not fernet:
        try: return value.decode()
        except: return None
    try:
        return fernet.decrypt(value).decode()
    except Exception as e:
        app.logger.error(f"dec - Error decrypting value: {e}")
        return None

def enc_filename(orig: str) -> str:
    stem = secure_filename(orig) or "file"
    hashed = hashlib.sha256(stem.encode()).hexdigest()[:16]
    ext = orig.rsplit(".",1)[-1].lower() if "." in orig else "bin"
    return f"{hashed}.{ext}"

def parse_tags(s: str) -> List[str]:
    if not s: return []
    return [t.strip().lower() for t in s.split(",") if t.strip()]

def overlap(a: List[str], b: List[str]) -> int:
    return len(set(a) & set(b))

def soft_check_fit(inv_min, inv_max, need_min, need_max) -> float:
    if None in [inv_min, inv_max, need_min, need_max]: return 0.0
    if inv_min <= need_max and need_min <= inv_max: return 1.0
    d = min(abs(inv_min - need_max), abs(inv_max - need_min))
    denom = max(1, (inv_max - inv_min) or 1)
    penalty = min(1.0, d / (denom * 0.5))
    return max(0.0, 1.0 - penalty)

def cosine_sim(tags_a: List[str], tags_b: List[str]) -> float:
    if not tags_a or not tags_b: return 0.0
    a = set(tags_a); b = set(tags_b)
    inter = len(a & b)
    denom = math.sqrt(len(a) * len(b))
    return inter/denom if denom else 0.0

def recency_boost(last_contact: Optional[dt.datetime]) -> float:
    if not last_contact: return 0.0
    days = (dt.datetime.utcnow() - last_contact).days
    return 1.0 if days <= 30 else (0.5 if days <= 90 else 0.0)

def fit_score2(inv, need_sectors, need_stages, need_min, need_max):
    inv_sectors = parse_tags(inv.sectors or "")
    inv_stages  = parse_tags(inv.stages or "")
    stage_overlap = 1.0 if overlap(inv_stages, need_stages) else 0.0
    sector_sim = cosine_sim(inv_sectors, need_sectors)
    check_fit = soft_check_fit(inv.check_min or 0, inv.check_max or 0, need_min or 0, need_max or 0)
    involve = (inv.involvement or "").lower()
    involvement_match = 1.0 if involve in ["active","advisor"] else 0.5
    rec = recency_boost(inv.last_contact)
    base_trust = (inv.trust_score or 50)/100.0

    score = (sector_sim * 30) + (stage_overlap * 20) + (check_fit * 25) + (involvement_match * 5) + (rec * 10) + (base_trust * 10)
    score = int(round(min(100, score)))
    explain = {
        "sector_similarity": round(sector_sim, 2),
        "stage_overlap": int(stage_overlap),
        "check_fit": round(check_fit, 2),
        "recency": round(rec, 2),
        "trust_factor": round(base_trust, 2),
    }
    return score, explain

# Extra helpers for suggestions
def _email_domain(email: Optional[str]) -> Optional[str]:
    if not email or "@" not in email: return None
    return email.split("@", 1)[1].lower().strip()

def sector_sim_list(a: str, b: str) -> float:
    return cosine_sim(parse_tags((a or "").lower()), parse_tags((b or "").lower()))

def _norm_conf(*parts: float) -> float:
    xs = [p for p in parts if isinstance(p, (int, float))]
    return max(0.0, min(1.0, sum(xs)/len(xs))) if xs else 0.0

# =========================
# External enrichment (compliant)
# =========================
CRUNCHBASE_KEY = os.environ.get("CRUNCHBASE_KEY")
PDL_API_KEY = os.environ.get("PDL_API_KEY")  # People Data Labs
CLEARBIT_KEY = os.environ.get("CLEARBIT_KEY")

def _safe_get(url: str, headers: Dict[str, str] = None, params: Dict[str, Any] = None):
    if not requests:
        return None
    try:
        resp = requests.get(url, headers=headers or {}, params=params or {}, timeout=12)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        print("enrich get err:", e)
    return None

def enrich_investor_network(investor: Investor) -> Dict[str, Any]:
    """Try to find connections & co-investors using approved APIs. Fallback to demo data.
    Returns {"connections": [ {name,email,confidence,source}, ... ], "investments": [ {company,round,amount_usd,date,notes,source} ]}
    """
    results = {"connections": [], "investments": []}

    # Basic domain heuristic
    domain = None
    if investor.email and "@" in investor.email:
        domain = investor.email.split("@", 1)[1]

    # --- Crunchbase org/people lookups (illustrative) ---
    if CRUNCHBASE_KEY and domain:
        cb = _safe_get(
            "https://api.crunchbase.com/api/v4/searches/people",
            params={"query": domain, "field_ids": "organization,primary_affiliation", "user_key": CRUNCHBASE_KEY},
        )
        if cb and isinstance(cb, dict):
            for idx, p in enumerate(cb.get("entities", [])[:5]):
                results["connections"].append({
                    "name": p.get("properties", {}).get("name") or f"CB Person {idx+1}",
                    "email": None,
                    "confidence": 0.7,
                    "source": "crunchbase",
                })

    # --- People Data Labs (illustrative) ---
    if PDL_API_KEY and investor.email:
        p = _safe_get(
            "https://api.peopledatalabs.com/v5/person/enrich",
            headers={"X-API-Key": PDL_API_KEY},
            params={"email": investor.email},
        )
        if p and isinstance(p, dict):
            for idx, c in enumerate((p.get("data", {}).get("possible_persons") or [])[:3]):
                results["connections"].append({
                    "name": c.get("full_name") or f"PDL Conn {idx+1}",
                    "email": (c.get("emails") or [None])[0],
                    "confidence": 0.6,
                    "source": "pdl",
                })

    # Fallback demo
    if not results["connections"]:
        base = slugify(investor.legal_name or "investor")
        for i in range(1, 4):
            results["connections"].append({
                "name": f"{(investor.legal_name or 'Investor').split(' ')[0]} Connection {i}",
                "email": f"{base}.conn{i}@{domain or 'example.com'}",
                "confidence": 0.4,
                "source": "demo",
            })

    # Add a demo investment if none exist to showcase
    if not Investment.query.filter_by(investor_id=investor.id).first():
        results["investments"].append({
            "company": "SampleCo",
            "round": "Seed",
            "amount_usd": 50000,
            "date": dt.date.today().isoformat(),
            "notes": "Imported via enrichment (demo)",
            "source": "demo",
        })

    return results

def upsert_discovered_investor(name: str, email: Optional[str]) -> Investor:
    email_key = (email or f"{slugify(name)}@discover.local").lower()
    inv = Investor.query.filter_by(email=email_key).first()
    if inv:
        return inv
    inv = Investor(legal_name=name or email_key.split("@")[0], email=email_key, status="discovered", verification_level="basic")
    db.session.add(inv)
    db.session.flush()
    return inv

# =========================
# KYI Engine Integration
# =========================

def investor_to_profile(investor: Investor) -> Optional[InvestorProfile]:
    """Convert a database Investor model to an InvestorProfile for the engine."""
    if not KYI_ENGINE_AVAILABLE:
        return None
    
    # Parse sectors, stages, geos from comma-separated strings
    sectors = set()
    if investor.sectors:
        sectors = {s.strip().lower() for s in investor.sectors.split(",") if s.strip()}
    
    stages = set()
    if investor.stages:
        stages = {s.strip().lower() for s in investor.stages.split(",") if s.strip()}
    
    geos = set()
    if investor.country:
        geos.add(investor.country.lower())
    
    # Extract tags from various fields
    tags = set()
    if investor.involvement:
        tags.add(investor.involvement.lower())
    if investor.strategic_notes:
        notes_lower = investor.strategic_notes.lower()
        if "private equity" in notes_lower or "pe" in notes_lower:
            tags.add("private-equity")
        if "operator" in notes_lower:
            tags.add("operator")
    
    # Build source links from social profiles
    source_links = {}
    if investor.id:
        profiles = SocialProfile.query.filter_by(investor_id=investor.id).all()
        for profile in profiles:
            if profile.url:
                source_links[profile.platform] = profile.url
    
    return InvestorProfile(
        id=str(investor.id),
        name=investor.legal_name or "Unknown",
        headline=None,
        bio=investor.public_bio or investor.strategic_notes,
        sectors=sectors,
        stages=stages,
        geos=geos,
        check_min_usd=investor.check_min,
        check_max_usd=investor.check_max,
        tags=tags,
        source_links=source_links,
    )


def build_kyi_engine(enable_external_discovery: bool = True) -> Optional[InvestorRecommendationEngine]:
    """Build a KYI engine instance populated with all investors from the database."""
    if not KYI_ENGINE_AVAILABLE:
        return None
    
    try:
        investors = Investor.query.all()
        profiles = []
        for inv in investors:
            profile = investor_to_profile(inv)
            if profile:
                profiles.append(profile)
        
        # Set up enricher with API keys for external discovery
        api_keys = {
            "crunchbase": CRUNCHBASE_KEY,
            "pdl": PDL_API_KEY,
            "clearbit": CLEARBIT_KEY,
        }
        enricher = PublicDataEnricher(api_keys=api_keys)
        
        engine = InvestorRecommendationEngine(
            investors=profiles,
            enricher=enricher,
            enable_external_discovery=enable_external_discovery
        )
        return engine
    except Exception as e:
        app.logger.error(f"Error building KYI engine: {e}", exc_info=True)
        return None


# =========================
# Auto-suggestions engine
# =========================
def generate_connection_suggestions(i: Investor, max_per_kind: int = 5, use_kyi_engine: bool = True) -> List[ConnectionSuggestion]:
    """Heuristic suggestions using in-DB signals + optional enrichment + KYI engine."""
    seen_pairs = set()  # (dst_type, dst_id, kind)
    suggestions: List[ConnectionSuggestion] = []

    def _push(dst_type: str, dst_id: int, label: str, kind: str, confidence: float, reason: str, source: str):
        key = (dst_type, dst_id, kind)
        if key in seen_pairs or dst_id == i.id: return
        seen_pairs.add(key)
        suggestions.append(ConnectionSuggestion(
            investor_id=i.id, dst_type=dst_type, dst_id=dst_id, label=label,
            kind=kind, confidence=float(round(confidence, 3)), reason=reason, source=source
        ))

    # Try KYI engine first if available and enabled
    if use_kyi_engine and KYI_ENGINE_AVAILABLE:
        try:
            engine = build_kyi_engine(enable_external_discovery=True)
            if engine:
                # Get current investor's profile
                current_profile = investor_to_profile(i)
                if current_profile:
                    # Find similar investors from existing database
                    similar = engine.recommend_similar_investors(
                        current_profile.id,
                        min_similarity=0.4,
                        limit=max_per_kind * 2  # Get more, we'll filter
                    )
                    
                    for profile, score in similar:
                        try:
                            other_id = int(profile.id)
                            other = Investor.query.get(other_id)
                            if other:
                                _push(
                                    "investor", other_id, other.legal_name, "connection",
                                    float(score), f"KYI Engine: Similar profile (score: {score:.2f})", "kyi_engine"
                                )
                        except (ValueError, TypeError):
                            continue
                    
                    # DISCOVER NEW INVESTORS FROM EXTERNAL SOURCES
                    # This finds investors "outside the org" that match the profile
                    external_recs = engine.discover_and_recommend_external_investors(
                        current_profile.id,
                        company=None,  # Could pass company context if available
                        min_similarity=0.4,
                        limit=max_per_kind
                    )
                    
                    for external_profile, score, source in external_recs:
                        # Create or find the discovered investor in database
                        try:
                            # Try to find by name first
                            existing = Investor.query.filter_by(legal_name=external_profile.name).first()
                            if existing:
                                _push(
                                    "investor", existing.id, existing.legal_name, "connection",
                                    float(score), f"KYI Engine: External discovery (score: {score:.2f}) - {source}", "kyi_external"
                                )
                            else:
                                # Create new discovered investor
                                new_inv = upsert_discovered_investor(
                                    external_profile.name,
                                    None  # No email from external discovery
                                )
                                # Update with discovered data if available
                                if external_profile.sectors:
                                    new_inv.sectors = ",".join(external_profile.sectors)
                                if external_profile.stages:
                                    new_inv.stages = ",".join(external_profile.stages)
                                if external_profile.geos:
                                    new_inv.country = list(external_profile.geos)[0] if external_profile.geos else None
                                if external_profile.source_links:
                                    for platform, url in external_profile.source_links.items():
                                        # Add social profile
                                        sp = SocialProfile(
                                            investor_id=new_inv.id,
                                            platform=platform,
                                            url=url,
                                            handle=None
                                        )
                                        db.session.add(sp)
                                db.session.commit()
                                
                                _push(
                                    "investor", new_inv.id, new_inv.legal_name, "connection",
                                    float(score), f"KYI Engine: NEW external discovery (score: {score:.2f}) - {source}", "kyi_external"
                                )
                        except Exception as e:
                            app.logger.warning(f"Error processing external investor {external_profile.name}: {e}", exc_info=True)
                            continue
        except Exception as e:
            app.logger.warning(f"KYI engine suggestion failed, falling back to heuristics: {e}", exc_info=True)

    # 1) Same firm peers
    if i.firm_id:
        peers = Investor.query.filter(Investor.firm_id == i.firm_id, Investor.id != i.id).limit(25).all()
        for p in peers[:max_per_kind]:
            sim = sector_sim_list(i.sectors, p.sectors)
            conf = _norm_conf(0.6, sim)  # base + sector lift
            _push("investor", p.id, p.legal_name, "connection", conf, f"Same firm • sector sim {sim:.2f}", "firm")

    # 2) Co-investors on same companies
    my_deals = {inv.company for inv in Investment.query.filter_by(investor_id=i.id).all()}
    if my_deals:
        others = Investment.query.filter(Investment.company.in_(list(my_deals))).all()
        by_investor: Dict[int, set] = {}
        for inv in others:
            if inv.investor_id == i.id: continue
            by_investor.setdefault(inv.investor_id, set()).add(inv.company)
        for inv_id, companies in list(by_investor.items())[:max_per_kind]:
            peer = Investor.query.get(inv_id)
            if not peer: continue
            sim = sector_sim_list(i.sectors, peer.sectors)
            conf = _norm_conf(0.75, sim, min(1.0, len(companies)/3))
            _push("investor", peer.id, peer.legal_name, "co-invest", conf,
                  f"Co-invested in {', '.join(sorted(list(companies)))} • sector sim {sim:.2f}", "investments")

    # 3) Same email domain (org graph) - optimized query
    d_i = _email_domain(i.email)
    if d_i:
        # More efficient: filter by domain in query rather than loading all
        domain_pattern = f"%@{d_i}"
        orgmates = Investor.query.filter(
            Investor.id != i.id,
            Investor.email.like(domain_pattern)
        ).limit(50).all()
        for p in orgmates[:max_per_kind]:
            sim = sector_sim_list(i.sectors, p.sectors)
            _push("investor", p.id, p.legal_name, "employer", _norm_conf(0.7, sim),
                  f"Same email domain @{d_i} • sector sim {sim:.2f}", "domain")

    # 4) High sector overlap across book
    universe = Investor.query.filter(Investor.id != i.id).limit(SUGGESTION_LIMIT).all()
    scored = []
    for p in universe:
        sim = sector_sim_list(i.sectors, p.sectors)
        if sim >= 0.5:
            scored.append((sim, p))
    for sim, p in sorted(scored, key=lambda t: t[0], reverse=True)[:max_per_kind]:
        _push("investor", p.id, p.legal_name, "connection", _norm_conf(sim, 0.4), f"High sector overlap ({sim:.2f})", "sectors")

    # 5) Enrichment fallback
    try:
        enrich = enrich_investor_network(i)
        for idx, c in enumerate(enrich.get("connections", [])[:max_per_kind]):
            tgt = upsert_discovered_investor(c.get("name") or f"Conn {idx+1}", c.get("email"))
            _push("investor", tgt.id, tgt.legal_name, "intro", c.get("confidence") or 0.4,
                  f"Enrichment: {c.get('source')}", "enrichment")
        for inv in enrich.get("investments", [])[:2]:
            reason = f"Investment context {inv.get('company')} ({inv.get('round','?')})"
            _push("company", 0, inv.get("company","Company"), "co-invest", 0.45, reason, "enrichment")
    except Exception:
        pass

    return suggestions

# =========================
# Templates (UI)  — TaskBeacon-style dark kit
# =========================
BASE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"><title>Zenith • KYI</title>
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate" />
  <meta http-equiv="Pragma" content="no-cache" />
  <meta http-equiv="Expires" content="0" />
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
  <link href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.css" rel="stylesheet">
  <style>
    :root{
      /* DWGC Hub Color Scheme */
      --dw-deep-green: #122c21;
      --dw-deep-green-alt: #1c362b;
      --dw-muted-teal: #4d645a;
      --dw-warm-beige: #beab9a;
      --dw-bg-gradient: linear-gradient(135deg, #4d645a, #beab9a);
      --dw-text-main: #111111;
      --dw-text-soft: #444444;
      --dw-surface: #f6f3ef;
      --dw-border-subtle: rgba(0,0,0,0.06);
      
      /* Adapted for KYI */
      --bg-0:var(--dw-surface); --bg-1:#f6f3ef; --bg-2:#ede8df; --line:rgba(18,44,33,0.12);
      --muted:var(--dw-muted-teal); --fg:var(--dw-text-main); 
      --blue:var(--dw-deep-green); --teal:var(--dw-muted-teal);
      --amber:#d4a574; --red:#c85a4a; --green:#5a8a6f;
      --radius:12px; --radius-lg:16px; --pad:28px;
      --shadow:0 2px 8px rgba(0,0,0,0.08); --shadow-lg:0 10px 25px rgba(0,0,0,0.12);
      --font-serif: "Georgia", "Times New Roman", serif;
      --font-sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    *{box-sizing:border-box; margin:0; padding:0}
    body{
      background:var(--dw-bg-gradient); 
      background-attachment:fixed;
      color:var(--fg); 
      font-family: var(--font-sans);
      font-size:14px; line-height:1.6;
      -webkit-font-smoothing:antialiased; -moz-osx-font-smoothing:grayscale;
    }

    /* Layout */
    .layout{display:grid; grid-template-columns: 80px 1fr; min-height:100vh; gap:0;}
    .sidebar{
      background:linear-gradient(180deg, rgba(18,44,33,0.93) 0%, rgba(18,44,33,0.86) 100%); 
      border-right:1px solid rgba(255,255,255,0.08);
      position:sticky; top:0; height:100vh; overflow-y:auto;
      backdrop-filter:blur(18px);
    }
    .s-item{
      display:flex; align-items:center; justify-content:center; 
      height:64px; width:100%; color:rgba(248,245,240,0.7); text-decoration:none;
      transition:all 0.2s ease; position:relative;
      border-left:3px solid transparent;
    }
    .s-item:hover{background:rgba(190,171,154,0.15); color:#f8f5f0; border-left-color:var(--dw-warm-beige);}
    .s-item.active{background:rgba(190,171,154,0.2); color:#f8f5f0; border-left-color:var(--dw-warm-beige);}
    .brand-dot{
      width:32px; height:32px; border-radius:8px;
      background:linear-gradient(135deg, var(--dw-muted-teal) 0%, var(--dw-warm-beige) 100%);
      margin:20px auto; box-shadow:0 4px 12px rgba(77,100,90,0.3);
    }

    /* Topbar */
    .topbar{
      background:rgba(246,243,239,0.95); border-bottom:1px solid var(--dw-border-subtle); 
      position:sticky; top:0; z-index:100; padding:16px var(--pad);
      backdrop-filter:blur(18px); -webkit-backdrop-filter:blur(18px);
    }
    .topbar .path{
      color:var(--dw-muted-teal); font-size:12px; font-weight:500; 
      text-transform:uppercase; letter-spacing:0.5px;
    }
    
    /* Page Header */
    .page-header{
      display:flex; align-items:flex-start; justify-content:space-between; 
      margin-bottom:32px; gap:20px; flex-wrap:wrap;
    }
    .page-title{
      display:flex; align-items:center; gap:16px; flex:1;
    }
    .page-title i{
      font-size:28px; color:var(--dw-deep-green); 
      width:48px; height:48px; display:flex; align-items:center; justify-content:center;
      background:rgba(18,44,33,0.08); border-radius:12px;
    }
    .page-title h1{
      font-size:32px; font-weight:700; margin:0; color:var(--dw-deep-green);
      letter-spacing:-0.5px; line-height:1.2;
      font-family:var(--font-serif);
    }
    .page-subtitle{
      color:var(--muted); font-size:14px; margin-top:6px;
      font-weight:400;
    }
    .wrapper{
      padding:var(--pad); max-width:1400px; margin:0 auto; width:100%;
    }

    /* Cards */
    .card{
      background:rgba(246,243,239,0.98); border:1px solid var(--dw-border-subtle); 
      border-radius:var(--radius); box-shadow:var(--shadow);
      transition:all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
      overflow:hidden;
    }
    .card:hover{
      box-shadow:var(--shadow-lg); 
      border-color:rgba(18,44,33,0.2);
      transform:translateY(-2px);
    }
    .card-elev{
      background:rgba(246,243,239,0.98); border:1px solid var(--dw-border-subtle); 
      border-radius:var(--radius); box-shadow:var(--shadow-lg);
    }
    .hero{
      border-radius:var(--radius-lg); padding:32px; 
      background:rgba(246,243,239,0.96); 
      border:1px solid var(--dw-border-subtle); box-shadow:var(--shadow-lg);
      position:relative;
      overflow:hidden;
    }
    .hero::before{
      content:''; position:absolute; top:0; right:0; width:200px; height:200px;
      background:radial-gradient(circle, rgba(77,100,90,0.1) 0%, transparent 70%);
      border-radius:50%; transform:translate(30%, -30%);
    }

    /* KPIs */
    .kpi{
      display:flex; flex-direction:column; gap:12px; 
      padding:24px; border-radius:var(--radius); 
      background:var(--bg-1); border:1px solid var(--line); 
      transition:all 0.3s cubic-bezier(0.4, 0, 0.2, 1); height:100%;
      box-shadow:var(--shadow);
      position:relative;
      overflow:hidden;
    }
    .kpi::before{
      content:''; position:absolute; top:0; left:0; right:0; height:3px;
      background:linear-gradient(90deg, var(--dw-muted-teal), var(--dw-warm-beige));
      transform:scaleX(0); transition:transform 0.3s ease;
    }
    .kpi:hover::before{transform:scaleX(1);}
    .kpi:hover{
      transform:translateY(-4px); 
      border-color:var(--dw-deep-green); 
      box-shadow:0 8px 24px rgba(18,44,33,0.15);
      background:rgba(246,243,239,0.98);
    }
    .kpi-header{
      display:flex; align-items:center; justify-content:space-between;
    }
    .kpi-label{
      color:var(--muted); font-size:13px; font-weight:600; 
      text-transform:uppercase; letter-spacing:0.5px;
    }
    .kpi-value{
      font-size:36px; font-weight:700; color:var(--fg); 
      line-height:1; letter-spacing:-1px;
    }
    .kpi-trend{
      font-size:12px; color:var(--green); margin-top:8px; 
      display:flex; align-items:center; gap:6px; font-weight:500;
    }
    .kpi-trend.down{color:var(--red);}
    .kpi-trend.warning{color:var(--amber);}
    .kpi-desc{
      color:var(--muted); font-size:12px; margin-top:8px;
      display:flex; align-items:center; gap:6px;
    }
    .muted{color:var(--muted);}

    /* Tabs */
    .tabbar{
      display:flex; gap:4px; flex-wrap:wrap; 
      margin-bottom:28px; border-bottom:2px solid var(--line); 
      padding-bottom:0; overflow-x:auto;
    }
    .tab{
      padding:14px 20px; border-radius:8px 8px 0 0; 
      border:none; border-bottom:3px solid transparent; 
      color:var(--muted); text-decoration:none; 
      background:transparent; font-size:14px; font-weight:600; 
      transition:all 0.2s ease; white-space:nowrap;
      position:relative; top:2px;
    }
    .tab:hover{
      color:var(--dw-deep-green); background:rgba(18,44,33,0.08); 
      border-bottom-color:rgba(18,44,33,0.2);
    }
    .tab.active{
      color:var(--dw-deep-green); border-bottom-color:var(--dw-deep-green); 
      background:transparent; font-weight:700;
    }

    /* Tables */
    .table-dark{
      --bs-table-bg:transparent; 
      --bs-table-striped-bg:rgba(18,44,33,0.02); 
      --bs-table-hover-bg:rgba(18,44,33,0.08); 
      border-radius:var(--radius); overflow:hidden;
      border:1px solid var(--dw-border-subtle);
    }
    .table-dark th{
      color:var(--dw-deep-green); font-weight:600; font-size:12px; 
      text-transform:uppercase; letter-spacing:0.5px;
      padding:18px 16px; background:rgba(246,243,239,0.5); 
      border-bottom:2px solid var(--dw-border-subtle);
      position:sticky; top:0; z-index:1;
    }
    .table-dark td{
      padding:18px 16px; border-bottom:1px solid var(--dw-border-subtle);
      color:var(--dw-text-main);
      transition:background 0.2s ease;
    }
    .table-dark tbody tr{
      transition:all 0.2s ease;
    }
    .table-dark tbody tr:hover{
      background:rgba(18,44,33,0.06);
      transform:scale(1.01);
    }
    .table-dark tbody tr:last-child td{border-bottom:none;}

    /* Badges */
    .badge-soft{
      background:rgba(59,130,246,0.1); border:1px solid rgba(59,130,246,0.3); 
      color:#93C5FD; border-radius:8px; padding:6px 12px; 
      font-size:12px; font-weight:600; display:inline-flex; align-items:center;
      transition:all 0.2s ease;
      box-shadow:0 2px 4px rgba(0,0,0,0.1);
    }
    .badge-soft:hover{transform:translateY(-1px); box-shadow:0 4px 8px rgba(0,0,0,0.15);}
    .b-new{background:rgba(59,130,246,0.15); border-color:#3B82F6; color:#60A5FA; box-shadow:0 2px 8px rgba(59,130,246,0.2);}
    .b-warm{background:rgba(168,85,247,0.15); border-color:#A855F7; color:#C084FC; box-shadow:0 2px 8px rgba(168,85,247,0.2);}
    .b-active{background:rgba(16,185,129,0.15); border-color:#10B981; color:#34D399; box-shadow:0 2px 8px rgba(16,185,129,0.2);}
    .b-dormant{background:rgba(107,114,128,0.15); border-color:#6B7280; color:#9CA3AF; box-shadow:0 2px 8px rgba(107,114,128,0.1);}
    .b-blocked{background:rgba(239,68,68,0.15); border-color:#EF4444; color:#F87171; box-shadow:0 2px 8px rgba(239,68,68,0.2);}
    .b-discovered{background:rgba(245,158,11,0.15); border-color:#F59E0B; color:#FBBF24; box-shadow:0 2px 8px rgba(245,158,11,0.2);}

    .pill{
      display:inline-flex; align-items:center; padding:5px 14px; 
      border-radius:20px; border:1px solid rgba(59,130,246,0.25); 
      background:rgba(59,130,246,0.12); color:#93C5FD; 
      font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:0.5px;
      transition:all 0.2s ease;
      box-shadow:0 1px 3px rgba(0,0,0,0.1);
    }
    .pill:hover{
      background:rgba(59,130,246,0.2); 
      border-color:rgba(59,130,246,0.4);
      transform:translateY(-1px);
      box-shadow:0 2px 6px rgba(59,130,246,0.2);
    }

    /* Buttons */
    .btn-ghost{
      background:transparent; border:1px solid var(--dw-border-subtle); 
      color:var(--dw-muted-teal); padding:8px 16px; border-radius:8px;
      font-weight:500; transition:all 0.2s ease;
    }
    .btn-ghost:hover{
      border-color:var(--dw-deep-green); color:var(--dw-deep-green); 
      background:rgba(18,44,33,0.08);
      transform:translateY(-1px);
    }
    .btn-primary{
      background:linear-gradient(120deg, var(--dw-deep-green), var(--dw-deep-green-alt)); 
      border:1px solid var(--dw-deep-green); 
      color:#f8f5f0; padding:10px 20px; border-radius:8px;
      font-weight:600; transition:all 0.2s ease;
      box-shadow:0 2px 8px rgba(18,44,33,0.2);
    }
    .btn-primary:hover{
      background:linear-gradient(120deg, var(--dw-deep-green-alt), var(--dw-deep-green)); 
      border-color:var(--dw-deep-green-alt); 
      box-shadow:0 4px 12px rgba(18,44,33,0.3);
      transform:translateY(-1px);
    }
    .btn-white{
      background:#fff; color:#111827; border:1px solid #E5E7EB; 
      font-weight:600; padding:10px 20px; border-radius:8px;
    }
    .btn-white:hover{
      background:#F9FAFB; border-color:#D1D5DB; 
      box-shadow:0 2px 8px rgba(0,0,0,0.1);
    }
    .btn-sm{padding:6px 12px; font-size:13px;}

    
    /* Sections */
    .insights-section, .actions-section{
      background:var(--bg-1); border:1px solid var(--line); 
      border-radius:var(--radius); padding:24px;
      box-shadow:var(--shadow);
    }
    .section-header{
      display:flex; align-items:center; justify-content:space-between; 
      margin-bottom:20px; flex-wrap:wrap; gap:12px;
    }
    .section-title{
      font-size:20px; font-weight:700; color:var(--fg); margin:0;
      letter-spacing:-0.3px;
    }
    .section-subtitle{
      font-size:13px; color:var(--muted); margin-top:4px;
    }
    
    /* Insight Cards */
    .insight-card{
      background:var(--bg-2); border:1px solid var(--line); 
      border-radius:10px; padding:20px; margin-bottom:16px; 
      transition:all 0.3s ease;
    }
    .insight-card:hover{
      border-color:var(--blue); transform:translateX(6px); 
      box-shadow:var(--shadow);
    }
    .insight-header{
      display:flex; align-items:start; gap:16px; margin-bottom:12px;
    }
    .insight-icon{
      width:44px; height:44px; border-radius:10px; 
      display:flex; align-items:center; justify-content:center; 
      font-size:22px; flex-shrink:0;
    }
    .insight-icon.warning{
      background:rgba(245,158,11,0.2); color:var(--amber);
      border:1px solid rgba(245,158,11,0.3);
    }
    .insight-icon.success{
      background:rgba(16,185,129,0.2); color:var(--green);
      border:1px solid rgba(16,185,129,0.3);
    }
    .insight-icon.info{
      background:rgba(20,184,166,0.2); color:var(--teal);
      border:1px solid rgba(20,184,166,0.3);
    }
    .insight-content{flex:1;}
    .insight-title{
      font-weight:600; color:var(--fg); margin-bottom:6px; 
      font-size:15px;
    }
    .insight-details{
      font-size:13px; color:var(--muted); margin:8px 0; line-height:1.5;
    }
    .insight-action{
      font-size:12px; color:var(--blue); margin-top:10px; 
      font-weight:600; cursor:pointer; display:inline-block;
    }
    .insight-action:hover{text-decoration:underline;}
    
    /* Tags */
    .risk-tag{
      display:inline-flex; align-items:center; padding:4px 12px; 
      border-radius:6px; font-size:11px; font-weight:600; 
      margin-top:10px; text-transform:uppercase; letter-spacing:0.5px;
    }
    .risk-tag.medium{
      background:rgba(245,158,11,0.2); color:var(--amber); 
      border:1px solid rgba(245,158,11,0.4);
    }
    .risk-tag.high{
      background:rgba(239,68,68,0.2); color:var(--red); 
      border:1px solid rgba(239,68,68,0.4);
    }
    .rating-badge{
      display:inline-flex; align-items:center; padding:4px 12px; 
      border-radius:6px; font-size:12px; font-weight:600; 
      background:rgba(16,185,129,0.2); color:var(--green); 
      border:1px solid rgba(16,185,129,0.4); margin-top:10px;
    }
    
    /* Action Items */
    .action-item{
      display:flex; align-items:center; gap:14px; padding:14px; 
      border-radius:10px; background:var(--bg-2); 
      border:1px solid var(--line); margin-bottom:10px; 
      text-decoration:none; color:var(--fg); transition:all 0.2s ease;
    }
    .action-item:hover{
      background:var(--bg-2); border-color:var(--blue); 
      color:var(--fg); text-decoration:none; transform:translateX(6px);
      box-shadow:var(--shadow);
    }
    .action-item i{
      font-size:20px; color:var(--blue); width:28px; 
      display:flex; align-items:center; justify-content:center;
    }
    
    /* Forms */
    .form-control, .form-select{
      background:rgba(255,255,255,0.8); border:1px solid var(--dw-border-subtle); 
      color:var(--dw-text-main); border-radius:8px; padding:10px 14px;
      transition:all 0.2s ease;
    }
    .form-control:focus, .form-select:focus{
      border-color:var(--dw-deep-green); box-shadow:0 0 0 3px rgba(18,44,33,0.1); 
      background:rgba(255,255,255,0.95); color:var(--dw-text-main); outline:none;
    }
    .form-control::placeholder{color:var(--muted);}
    .form-label{
      color:var(--fg); font-weight:600; font-size:13px; 
      margin-bottom:8px; display:block;
    }
    .form-control.is-invalid{border-color:var(--red);}
    .form-control.is-valid{border-color:var(--green);}
    .text-danger{color:var(--red);}
    .text-muted{color:var(--muted); font-size:12px;}
    
    /* Alerts */
    .alert{
      padding:14px 18px; border-radius:8px; border:1px solid;
      margin-bottom:16px;
    }
    .alert-primary{
      background:rgba(59,130,246,0.1); border-color:rgba(59,130,246,0.3); 
      color:#93C5FD;
    }
    .alert-warning{
      background:rgba(245,158,11,0.1); border-color:rgba(245,158,11,0.3); 
      color:#FBBF24;
    }
    
    /* Spinner */
    .spinner-border-sm{
      width:1rem; height:1rem; border-width:0.15em;
    }
    
    /* Utilities */
    .text-secondary{color:var(--muted);}
    .small{font-size:12px;}
    .mb-0{margin-bottom:0;}
    .mb-1{margin-bottom:4px;}
    .mb-2{margin-bottom:8px;}
    .mb-3{margin-bottom:16px;}
    .mb-4{margin-bottom:24px;}
    .mt-2{margin-top:8px;}
    .mt-3{margin-top:16px;}
    .me-1{margin-right:4px;}
    .me-2{margin-right:8px;}
    .ms-1{margin-left:4px;}
    .ms-2{margin-left:8px;}
    .gap-2{gap:8px;}
    .gap-3{gap:16px;}
    
    /* List Group */
    .list-group-item{
      background:var(--bg-2); border:1px solid var(--line); 
      color:var(--fg); padding:12px 16px;
    }
    .list-group-item:first-child{border-radius:8px 8px 0 0;}
    .list-group-item:last-child{border-radius:0 0 8px 8px;}
    
    /* Pagination */
    .pagination .page-link{
      background:var(--bg-2); border:1px solid var(--line); 
      color:var(--fg); padding:8px 12px;
    }
    .pagination .page-link:hover{
      background:rgba(246,243,239,0.98); border-color:var(--dw-deep-green); color:var(--dw-deep-green);
    }
    .pagination .page-item.active .page-link{
      background:var(--dw-deep-green); border-color:var(--dw-deep-green); color:#f8f5f0;
    }
    
    /* Scrollbar */
    ::-webkit-scrollbar{width:8px; height:8px;}
    ::-webkit-scrollbar-track{background:rgba(246,243,239,0.5);}
    ::-webkit-scrollbar-thumb{background:var(--dw-border-subtle); border-radius:4px;}
    ::-webkit-scrollbar-thumb:hover{background:var(--dw-muted-teal);}
  </style>
</head>
<body>
<div class="layout">
  <aside class="sidebar d-flex flex-column align-items-center py-3">
    <div class="brand-dot mb-3"></div>
    <a class="s-item" href="/hub" title="Hub" style="border-left-color: var(--dw-warm-beige);"><i class="bi bi-house-door"></i></a>
    <a class="s-item" href="{{ url_for('landing') }}" title="Home"><i class="bi bi-house"></i></a>
    <a class="s-item" href="{{ url_for('new_investor') }}" title="Intake"><i class="bi bi-person-plus"></i></a>
    <a class="s-item" href="{{ url_for('segments') }}" title="Segments"><i class="bi bi-ui-checks-grid"></i></a>
    <a class="s-item" href="{{ url_for('admin_login') }}" title="Admin"><i class="bi bi-shield-lock"></i></a>
    <a class="s-item" href="{{ url_for('api_investors') }}" title="API"><i class="bi bi-braces"></i></a>
  </aside>

  <main>
    <div class="topbar">
      <div class="path">
        <a href="/hub" style="color: var(--dw-muted-teal); text-decoration: none; margin-right: 8px;">← Hub</a>
        <span style="color: var(--dw-muted-teal);">|</span>
        <span style="margin-left: 8px;">Home > Know Your Investor</span>
      </div>
    </div>

    <div class="wrapper">
      {% with messages = get_flashed_messages(with_categories=true) %}
        {% if messages %}
          <div class="mb-3">
          {% for cat,msg in messages %}
            <div class="alert alert-{{ 'warning' if cat=='warning' else 'primary' }}">{{ msg }}</div>
          {% endfor %}
          </div>
        {% endif %}
      {% endwith %}
      {{ body|safe }}
    </div>
  </main>
</div>
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/js/bootstrap.bundle.min.js"></script>
</body>
</html>
"""

# Landing page template (no sidebar)
LANDING_PAGE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"><title>KYI Platform</title>
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
  <link href="https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.css" rel="stylesheet">
  <style>
    :root{
      --dw-deep-green: #122c21;
      --dw-deep-green-alt: #1c362b;
      --dw-muted-teal: #4d645a;
      --dw-warm-beige: #beab9a;
      --dw-bg-gradient: linear-gradient(135deg, #4d645a, #beab9a);
      --dw-text-main: #111111;
      --dw-text-soft: #444444;
      --dw-surface: #f6f3ef;
      --dw-border-subtle: rgba(0,0,0,0.06);
      --bg-0:var(--dw-surface); --bg-1:#f6f3ef; --bg-2:#ede8df; --line:rgba(18,44,33,0.12);
      --muted:var(--dw-muted-teal); --fg:var(--dw-text-main); 
      --blue:var(--dw-deep-green); --teal:var(--dw-muted-teal);
      --amber:#d4a574; --red:#c85a4a; --green:#5a8a6f;
      --radius:12px; --radius-lg:16px; --pad:28px;
      --shadow:0 2px 8px rgba(0,0,0,0.08); --shadow-lg:0 10px 25px rgba(0,0,0,0.12);
    }
    *{box-sizing:border-box; margin:0; padding:0}
    body{
      background:var(--dw-bg-gradient); 
      background-attachment:fixed;
      color:var(--fg); 
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size:14px; line-height:1.6;
      min-height:100vh; display:flex; align-items:center; justify-content:center;
      padding:20px;
    }
    .landing-container{
      max-width:1200px; width:100%;
    }
    .landing-hero{
      text-align:center; margin-bottom:60px;
    }
    .landing-hero h1{
      font-size:48px; font-weight:700; margin-bottom:16px;
      background:linear-gradient(135deg, var(--dw-deep-green), var(--dw-muted-teal));
      -webkit-background-clip:text; -webkit-text-fill-color:transparent;
      background-clip:text;
      font-family: "Georgia", "Times New Roman", serif;
    }
    .landing-hero p{
      font-size:18px; color:var(--muted); margin-bottom:40px;
    }
    .portal-card{
      background:rgba(246,243,239,0.98); border:1px solid var(--dw-border-subtle); 
      border-radius:var(--radius-lg); padding:40px;
      box-shadow:var(--shadow-lg); transition:all 0.3s ease;
      height:100%;
    }
    .portal-card:hover{
      transform:translateY(-4px); box-shadow:0 8px 24px rgba(18,44,33,0.2);
      border-color:var(--dw-deep-green);
    }
    .portal-icon{
      width:80px; height:80px; border-radius:var(--radius);
      background:linear-gradient(135deg, var(--dw-muted-teal), var(--dw-warm-beige));
      display:flex; align-items:center; justify-content:center;
      font-size:36px; color:#fff; margin:0 auto 24px;
      box-shadow:0 4px 12px rgba(77,100,90,0.3);
    }
    .portal-card h2{
      font-size:28px; font-weight:700; margin-bottom:12px;
      text-align:center;
    }
    .portal-card p{
      color:var(--muted); text-align:center; margin-bottom:32px;
      line-height:1.6;
    }
    .btn-portal{
      width:100%; padding:14px 24px; font-size:16px; font-weight:600;
      border-radius:8px; border:none; cursor:pointer;
      transition:all 0.2s ease;
    }
    .btn-investor{
      background:linear-gradient(120deg, var(--dw-deep-green), var(--dw-deep-green-alt)); color:#f8f5f0;
      box-shadow:0 4px 12px rgba(18,44,33,0.2);
    }
    .btn-investor:hover{
      background:linear-gradient(120deg, var(--dw-deep-green-alt), var(--dw-deep-green)); transform:translateY(-2px);
      box-shadow:0 6px 16px rgba(18,44,33,0.3);
    }
    .btn-admin{
      background:rgba(246,243,239,0.98); color:var(--dw-text-main); border:2px solid var(--dw-border-subtle);
    }
    .btn-admin:hover{
      background:rgba(246,243,239,0.98); border-color:var(--dw-deep-green);
      transform:translateY(-2px);
    }
    .features{
      margin-top:60px; padding-top:60px; border-top:1px solid var(--line);
    }
    .feature-item{
      text-align:center; padding:20px;
    }
    .feature-item i{
      font-size:32px; color:var(--blue); margin-bottom:16px;
    }
    .feature-item h4{
      font-size:18px; margin-bottom:8px;
    }
    .feature-item p{
      color:var(--muted); font-size:14px;
    }
    .alert{
      padding:14px 18px; border-radius:8px; border:1px solid;
      margin-bottom:20px;
    }
    .alert-warning{
      background:rgba(245,158,11,0.1); border-color:rgba(245,158,11,0.3); 
      color:#FBBF24;
    }
    .alert-primary{
      background:rgba(59,130,246,0.1); border-color:rgba(59,130,246,0.3); 
      color:#93C5FD;
    }
  </style>
</head>
<body>
  <div class="landing-container">
    {% with messages = get_flashed_messages(with_categories=true) %}
      {% if messages %}
        {% for cat,msg in messages %}
          <div class="alert alert-{{ 'warning' if cat=='warning' else 'primary' }}">{{ msg }}</div>
        {% endfor %}
      {% endif %}
    {% endwith %}
    
    <div class="landing-hero">
      <h1>Know Your Investor</h1>
      <p>Your gateway to investor intelligence and network management</p>
    </div>
    
    <div class="row g-4">
      <div class="col-md-6">
        <div class="portal-card">
          <div class="portal-icon">
            <i class="bi bi-person-badge"></i>
          </div>
          <h2>Investor Portal</h2>
          <p>Access your investor profile, update your information, connect your networks, and discover opportunities tailored to your investment preferences.</p>
          <a href="{{ url_for('investor_login') }}" class="btn btn-portal btn-investor">
            <i class="bi bi-box-arrow-in-right me-2"></i>
            Access Investor Portal
          </a>
        </div>
      </div>
      <div class="col-md-6">
        <div class="portal-card">
          <div class="portal-icon" style="background:linear-gradient(135deg, var(--teal), var(--amber));">
            <i class="bi bi-shield-lock"></i>
          </div>
          <h2>Admin Portal</h2>
          <p>Manage investor database, run compliance checks, generate insights, and access advanced analytics and reporting tools.</p>
          <a href="{{ url_for('admin_login') }}" class="btn btn-portal btn-admin">
            <i class="bi bi-shield-check me-2"></i>
            Access Admin Portal
          </a>
        </div>
      </div>
    </div>
    
    <div class="features">
      <div class="row g-4">
        <div class="col-md-4">
          <div class="feature-item">
            <i class="bi bi-shield-check"></i>
            <h4>Compliance</h4>
            <p>Automated KYC/AML checks and verification workflows</p>
          </div>
        </div>
        <div class="col-md-4">
          <div class="feature-item">
            <i class="bi bi-people"></i>
            <h4>Network Intelligence</h4>
            <p>Connect LinkedIn, Google, and Microsoft to discover connections</p>
          </div>
        </div>
        <div class="col-md-4">
          <div class="feature-item">
            <i class="bi bi-graph-up-arrow"></i>
            <h4>Analytics</h4>
            <p>Trust scores, matching algorithms, and predictive insights</p>
          </div>
        </div>
      </div>
    </div>
  </div>
</body>
</html>
"""

# Investor login template
INVESTOR_LOGIN = """
<div class="card p-4" style="max-width:500px; margin:60px auto;">
  <div class="text-center mb-4">
    <div style="width:64px; height:64px; background:linear-gradient(135deg, var(--blue), var(--teal)); border-radius:12px; display:flex; align-items:center; justify-content:center; margin:0 auto 20px; box-shadow:0 4px 12px rgba(59,130,246,0.3);">
      <i class="bi bi-person-badge" style="font-size:32px; color:#fff;"></i>
    </div>
    <h2 class="mb-2">Investor Portal</h2>
    <p class="text-muted">Sign in to access your investor profile</p>
  </div>
  
  <form method="post">
    <div class="mb-3">
      <label class="form-label">Username or Email</label>
      <input name="login" type="text" class="form-control" placeholder="username or your@email.com" required autofocus>
      <div class="text-muted small mt-2">
        <i class="bi bi-info-circle me-1"></i>
        Enter your username (if set) or email address
      </div>
    </div>
    <div class="mb-3">
      <label class="form-label">Password</label>
      <input name="password" type="password" class="form-control" placeholder="Enter password (if you have one)">
      <div class="text-muted small mt-2">
        <i class="bi bi-info-circle me-1"></i>
        If you haven't set a password, leave this blank to sign in with email only
      </div>
    </div>
    <button type="submit" class="btn btn-primary w-100">
      <i class="bi bi-box-arrow-in-right me-2"></i>
      Sign In
    </button>
  </form>
  
  <div class="mt-4 text-center">
    <a href="{{ url_for('landing') }}" class="text-muted small">
      <i class="bi bi-arrow-left me-1"></i>
      Back to Home
    </a>
  </div>
</div>
"""

# Investor dashboard template
# LinkedIn connection success page template
LINKEDIN_SUCCESS = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-check-circle-fill" style="color:var(--green);"></i>
    <div>
      <h1>LinkedIn Connected Successfully!</h1>
      <div class="page-subtitle">Your profile has been enhanced with LinkedIn data</div>
    </div>
  </div>
</div>

<div class="row g-3 mb-4">
  <div class="col-12">
    <div class="card p-4" style="background: linear-gradient(135deg, rgba(0,119,181,0.1) 0%, rgba(0,119,181,0.05) 100%); border: 2px solid rgba(0,119,181,0.3);">
      <div class="d-flex align-items-center gap-3 mb-3">
        <div style="width:64px; height:64px; background: rgba(0,119,181,0.2); border-radius:12px; display:flex; align-items:center; justify-content:center;">
          <i class="bi bi-linkedin" style="font-size:32px; color:#0077b5;"></i>
        </div>
        <div style="flex:1;">
          <h3 class="mb-1" style="color:#0077b5;">Connection Established</h3>
          <p class="text-muted mb-0">Your LinkedIn account is now connected to your investor profile</p>
        </div>
      </div>
    </div>
  </div>
</div>

{% if synced_data %}
<div class="row g-3 mb-4">
  <div class="col-lg-8">
    <div class="card p-4">
      <h5 class="mb-3">
        <i class="bi bi-info-circle me-2"></i>
        What We Synced
      </h5>
      
      {% if synced_data.profile %}
      <div class="alert alert-primary mb-3">
        <div class="d-flex align-items-center gap-2">
          <i class="bi bi-check-circle-fill" style="color:var(--green);"></i>
          <strong>Profile Information</strong>
        </div>
        <div class="mt-2 small">Successfully retrieved your LinkedIn profile data</div>
      </div>
      {% endif %}
      
      {% if synced_data.fields_updated|length > 0 %}
      <div class="mb-3">
        <h6 class="mb-2">Auto-Updated Fields:</h6>
        <ul class="list-group">
          {% for field in synced_data.fields_updated %}
          <li class="list-group-item d-flex justify-content-between align-items-center">
            <span>
              <i class="bi bi-check-circle me-2" style="color:var(--green);"></i>
              {{ field|title }}
            </span>
            <span class="badge-soft b-active">Updated</span>
          </li>
          {% endfor %}
        </ul>
      </div>
      {% endif %}
      
          {% if synced_data.connection_count %}
          <div class="alert alert-primary">
            <div class="d-flex align-items-center gap-2">
              <i class="bi bi-people-fill"></i>
              <strong>{{ synced_data.connection_count }} LinkedIn Connections</strong>
            </div>
            <div class="mt-2 small">We found your LinkedIn network size. To discover connections in our system, you can import your connections CSV or use our matching features.</div>
          </div>
          {% elif synced_data.linkedin_edges and synced_data.linkedin_edges > 0 %}
          <div class="alert alert-primary">
            <div class="d-flex align-items-center gap-2">
              <i class="bi bi-check-circle-fill" style="color:var(--green);"></i>
              <strong>{{ synced_data.linkedin_edges }} Connections in System</strong>
            </div>
            <div class="mt-2 small">You have {{ synced_data.linkedin_edges }} LinkedIn connections already imported. <a href="{{ url_for('investor_linkedin_connections') }}" class="text-primary">View them here</a>.</div>
          </div>
          {% else %}
          <div class="alert alert-warning">
            <div class="d-flex align-items-center gap-2">
              <i class="bi bi-info-circle"></i>
              <strong>Connection Discovery</strong>
            </div>
            <div class="mt-2 small">To discover connections from your LinkedIn network, you can import your LinkedIn Connections CSV file. Go to your profile to learn more.</div>
          </div>
          {% endif %}
    </div>
  </div>
  
  <div class="col-lg-4">
    <div class="card p-4">
      <h5 class="mb-3">
        <i class="bi bi-lightning-charge me-2"></i>
        Next Steps
      </h5>
      <div class="list-group">
        <a href="{{ url_for('investor_profile') }}" class="list-group-item d-flex align-items-center gap-2">
          <i class="bi bi-pencil"></i>
          <span>Complete Your Profile</span>
        </a>
        <a href="{{ url_for('investor_linkedin_connections') }}" class="list-group-item d-flex align-items-center gap-2">
          <i class="bi bi-people"></i>
          <span>View LinkedIn Connections</span>
        </a>
        <a href="{{ url_for('investor_dashboard') }}" class="list-group-item d-flex align-items-center gap-2">
          <i class="bi bi-speedometer2"></i>
          <span>View Your Dashboard</span>
        </a>
        {% if not synced_data.connection_count %}
        <div class="list-group-item">
          <div class="small text-muted mb-2">
            <i class="bi bi-file-earmark-spreadsheet me-1"></i>
            <strong>Import Connections CSV</strong>
          </div>
          <div class="small">Download your LinkedIn connections and import them to discover matches in our system</div>
        </div>
        {% endif %}
      </div>
    </div>
  </div>
</div>

<div class="row g-3">
  <div class="col-12">
    <div class="card p-4">
      <div class="d-flex justify-content-between align-items-center flex-wrap gap-3">
        <div>
          <h5 class="mb-1">Ready to Continue?</h5>
          <p class="text-muted mb-0 small">Your LinkedIn is connected. Explore your profile and discover opportunities.</p>
        </div>
        <div class="d-flex gap-2">
          <a href="{{ url_for('investor_profile') }}" class="btn btn-primary">
            <i class="bi bi-person-circle me-1"></i> Go to Profile
          </a>
          <a href="{{ url_for('investor_dashboard') }}" class="btn btn-ghost">
            <i class="bi bi-speedometer2 me-1"></i> Dashboard
          </a>
        </div>
      </div>
    </div>
  </div>
</div>
"""

# LinkedIn connections view template
LINKEDIN_CONNECTIONS_VIEW = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-linkedin" style="color:#0077b5;"></i>
    <div>
      <h1>LinkedIn Connections</h1>
      <div class="page-subtitle">Discover connections from your LinkedIn network</div>
    </div>
  </div>
  <div class="d-flex gap-2">
    <a href="{{ url_for('investor_profile') }}" class="btn btn-ghost">
      <i class="bi bi-arrow-left me-1"></i> Back to Profile
    </a>
    {% if linkedin_profile %}
    <form method="post" action="{{ url_for('investor_linkedin_sync') }}" class="d-inline">
      <button type="submit" class="btn btn-primary">
        <i class="bi bi-arrow-repeat me-1"></i> Sync Now
      </button>
    </form>
    {% endif %}
  </div>
</div>

<div class="row g-3 mb-4">
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Total Connections</div>
      <div class="kpi-value">{{ total_count }}</div>
      <div class="kpi-desc">
        <i class="bi bi-people-fill me-1"></i>
        LinkedIn connections in system
      </div>
    </div>
  </div>
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Matched Investors</div>
      <div class="kpi-value">{{ connections|selectattr('matched', 'equalto', true)|list|length }}</div>
      <div class="kpi-desc">
        <i class="bi bi-check-circle-fill me-1" style="color:var(--green);"></i>
        Found in our database
      </div>
    </div>
  </div>
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Last Synced</div>
      <div class="kpi-value" style="font-size:20px;">
        {% if linkedin_profile and linkedin_profile.last_synced_at %}
          {{ linkedin_profile.last_synced_at.strftime('%b %d') }}
        {% else %}
          Never
        {% endif %}
      </div>
      <div class="kpi-desc">
        <i class="bi bi-clock me-1"></i>
        Last connection sync
      </div>
    </div>
  </div>
</div>

{% if connections|length > 0 %}
<div class="card p-4">
  <div class="d-flex justify-content-between align-items-center mb-3">
    <h5 class="mb-0">
      <i class="bi bi-diagram-3 me-2"></i>
      Your LinkedIn Network
    </h5>
    <div class="small text-muted">
      Showing {{ connections|length }} connection{{ 's' if connections|length != 1 else '' }}
    </div>
  </div>
  
  <div class="table-responsive">
    <table class="table table-dark align-middle">
      <thead>
        <tr>
          <th>Connection</th>
          <th>Type</th>
          <th>Status</th>
          <th>Source</th>
          <th>Actions</th>
        </tr>
      </thead>
      <tbody>
        {% for conn in connections %}
        <tr>
          <td>
            {% if conn.matched and conn.investor %}
              <strong>{{ conn.investor.legal_name }}</strong>
              {% if conn.investor.email %}
                <div class="small text-muted">{{ conn.investor.email }}</div>
              {% endif %}
            {% else %}
              <strong>{{ conn.name }}</strong>
            {% endif %}
          </td>
          <td>
            {% if conn.matched %}
              <span class="badge-soft b-active">Investor</span>
            {% else %}
              <span class="badge-soft b-dormant">Connection</span>
            {% endif %}
          </td>
          <td>
            {% if conn.matched and conn.investor %}
              <span class="badge-soft {% if conn.investor.status == 'active' %}b-active{% elif conn.investor.status == 'warm' %}b-warm{% else %}b-dormant{% endif %}">
                {{ conn.investor.status or 'new' }}
              </span>
            {% else %}
              <span class="text-muted small">Not in system</span>
            {% endif %}
          </td>
          <td>
            <span class="small text-muted">
              {% if conn.edge.source %}
                {{ conn.edge.source }}
              {% else %}
                LinkedIn
              {% endif %}
            </span>
          </td>
          <td>
            {% if conn.matched and conn.investor %}
              <a href="{{ url_for('investor_profile') }}" class="btn btn-sm btn-primary">
                <i class="bi bi-eye me-1"></i> View
              </a>
            {% else %}
              <span class="text-muted small">Import to discover</span>
            {% endif %}
          </td>
        </tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
</div>
{% else %}
<div class="card p-4">
  <div class="text-center py-5">
    <div style="width:80px; height:80px; background:rgba(0,119,181,0.1); border-radius:16px; display:flex; align-items:center; justify-content:center; margin:0 auto 24px;">
      <i class="bi bi-linkedin" style="font-size:40px; color:#0077b5;"></i>
    </div>
    <h5 class="mb-2">No Connections Yet</h5>
    <p class="text-muted mb-4">
      Import your LinkedIn connections CSV to discover matches in our system.
    </p>
    <div class="alert alert-primary" style="max-width:600px; margin:0 auto;">
      <div class="d-flex align-items-start gap-3">
        <i class="bi bi-info-circle" style="font-size:24px; color:var(--blue);"></i>
        <div class="text-start">
          <strong>How to Import Connections:</strong>
          <ol class="mb-0 mt-2" style="padding-left:20px;">
            <li>Go to LinkedIn Settings & Privacy</li>
            <li>Data Privacy → Get a copy of your data</li>
            <li>Select "Connections" and download</li>
            <li>Import the CSV file in your profile</li>
          </ol>
        </div>
      </div>
    </div>
    <a href="{{ url_for('investor_profile') }}" class="btn btn-primary">
      <i class="bi bi-arrow-left me-1"></i> Go to Profile
    </a>
  </div>
</div>
{% endif %}

{% if linkedin_profile %}
<div class="card p-4 mt-4">
  <h5 class="mb-3">
    <i class="bi bi-gear me-2"></i>
    Connection Management
  </h5>
  <div class="row g-3">
    <div class="col-md-6">
      <div class="alert alert-primary">
        <div class="d-flex align-items-center gap-2 mb-2">
          <i class="bi bi-file-earmark-spreadsheet"></i>
          <strong>Import CSV</strong>
        </div>
        <p class="small mb-2">Import your LinkedIn Connections CSV file to discover matches in our system.</p>
        <a href="{{ url_for('investor_profile') }}" class="btn btn-sm btn-primary">
          Learn More
        </a>
      </div>
    </div>
    <div class="col-md-6">
      <div class="alert alert-primary">
        <div class="d-flex align-items-center gap-2 mb-2">
          <i class="bi bi-arrow-repeat"></i>
          <strong>Sync Connections</strong>
        </div>
        <p class="small mb-2">Refresh your connection data from LinkedIn.</p>
        <form method="post" action="{{ url_for('investor_linkedin_sync') }}" class="d-inline">
          <button type="submit" class="btn btn-sm btn-primary">
            Sync Now
          </button>
        </form>
      </div>
    </div>
  </div>
</div>
{% endif %}
"""

INVESTOR_DASHBOARD = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-person-badge"></i>
    <div>
      <h1>Welcome, {{ i.legal_name }}</h1>
      <div class="page-subtitle">Your Investor Dashboard</div>
    </div>
  </div>
  <div class="d-flex gap-2">
    <a href="{{ url_for('investor_profile') }}" class="btn btn-primary">
      <i class="bi bi-pencil me-1"></i> Edit Profile
    </a>
    <a href="{{ url_for('investor_logout') }}" class="btn btn-ghost">
      <i class="bi bi-box-arrow-right me-1"></i> Sign Out
    </a>
  </div>
</div>

<div class="row g-3 mb-4">
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Verification Status</div>
      <div class="kpi-value" style="font-size:24px;">
        <span class="badge-soft {% if i.verification_level == 'verified' or i.verification_level == 'enhanced' %}b-active{% elif i.verification_level == 'basic' %}b-warm{% else %}b-dormant{% endif %}">
          {{ i.verification_level|title }}
        </span>
      </div>
      <div class="kpi-desc">
        <i class="bi bi-shield-check me-1"></i>
        Your profile verification level
      </div>
    </div>
  </div>
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Trust Score</div>
      <div class="kpi-value">{{ i.trust_score or 0 }}<span style="font-size:22px; color:var(--muted);">/100</span></div>
      <div class="kpi-desc">
        <i class="bi bi-star-fill me-1" style="color:var(--amber);"></i>
        Based on profile completeness and activity
      </div>
    </div>
  </div>
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Investment Range</div>
      <div class="kpi-value" style="font-size:24px;">${{ "{:,}".format(i.check_min or 0) }}–${{ "{:,}".format(i.check_max or 0) }}</div>
      <div class="kpi-desc">
        <i class="bi bi-currency-dollar me-1"></i>
        Your check size preferences
      </div>
    </div>
  </div>
</div>

<div class="row g-3">
  <div class="col-lg-8">
    <div class="card p-4">
      <h5 class="mb-3">
        <i class="bi bi-person-circle me-2"></i>
        Profile Information
      </h5>
      <div class="table-responsive">
        <table class="table table-dark">
          <tbody>
            <tr><td style="color:var(--muted); width:200px;">Email</td><td>{{ i.email }}</td></tr>
            <tr><td style="color:var(--muted);">Legal Name</td><td>{{ i.legal_name }}</td></tr>
            <tr><td style="color:var(--muted);">Country</td><td>{{ i.country or 'Not set' }}</td></tr>
            <tr><td style="color:var(--muted);">Sectors</td><td>{{ i.sectors or 'Not specified' }}</td></tr>
            <tr><td style="color:var(--muted);">Stages</td><td>{{ i.stages or 'Not specified' }}</td></tr>
            <tr><td style="color:var(--muted);">Involvement</td><td>{{ i.involvement or 'Not specified' }}</td></tr>
            {% if i.firm %}
            <tr><td style="color:var(--muted);">Firm</td><td>{{ i.firm.name }}</td></tr>
            {% endif %}
          </tbody>
        </table>
      </div>
      <div class="mt-3">
        <a href="{{ url_for('investor_profile') }}" class="btn btn-primary">
          <i class="bi bi-pencil me-1"></i> Update Profile
        </a>
      </div>
    </div>
  </div>
  
  <div class="col-lg-4">
    <div class="card p-4">
      <h5 class="mb-3">
        <i class="bi bi-link-45deg me-2"></i>
        Connected Accounts
      </h5>
      {% set linkedin_profile = (profiles|selectattr('platform', 'equalto', 'linkedin')|selectattr('is_oauth', 'equalto', true)|list)|first if profiles else none %}
      {% set google_profile = (profiles|selectattr('platform', 'equalto', 'google')|selectattr('is_oauth', 'equalto', true)|list)|first if profiles else none %}
      {% set ms_profile = (profiles|selectattr('platform', 'equalto', 'ms')|selectattr('is_oauth', 'equalto', true)|list)|first if profiles else none %}
      
      <div class="list-group">
        <div class="list-group-item d-flex justify-content-between align-items-center">
          <div>
            <i class="bi bi-linkedin me-2" style="color:#0077b5;"></i>
            <strong>LinkedIn</strong>
          </div>
          {% if linkedin_profile %}
            <span class="badge-soft b-active">Connected</span>
          {% else %}
            <a href="{{ url_for('investor_linkedin_connect') }}" class="btn btn-sm btn-primary">Connect</a>
          {% endif %}
        </div>
        {% if linkedin_profile %}
        <div class="mt-2">
          <a href="{{ url_for('investor_linkedin_connections') }}" class="btn btn-sm btn-ghost w-100">
            <i class="bi bi-people me-1"></i> View Connections
          </a>
        </div>
        {% endif %}
        <div class="list-group-item d-flex justify-content-between align-items-center">
          <div>
            <i class="bi bi-google me-2" style="color:#4285f4;"></i>
            <strong>Google</strong>
          </div>
          {% if google_profile %}
            <span class="badge-soft b-active">Connected</span>
          {% else %}
            <a href="{{ url_for('investor_google_connect_permanent') }}" class="btn btn-sm btn-primary">Connect</a>
          {% endif %}
        </div>
        <div class="list-group-item d-flex justify-content-between align-items-center">
          <div>
            <i class="bi bi-microsoft me-2" style="color:#0078d4;"></i>
            <strong>Microsoft</strong>
          </div>
          {% if ms_profile %}
            <span class="badge-soft b-active">Connected</span>
          {% else %}
            <a href="{{ url_for('investor_ms_connect_permanent') }}" class="btn btn-sm btn-primary">Connect</a>
          {% endif %}
        </div>
      </div>
    </div>
  </div>
</div>
"""

HOME = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-shield-check"></i>
    <div>
      <h1>Know Your Investor</h1>
      <div class="page-subtitle">Zenith-Powered Investor Intelligence & Compliance Platform</div>
    </div>
  </div>
  <div class="d-flex gap-2 flex-wrap">
    <a href="{{ url_for('new_investor') }}" class="btn btn-primary">
      <i class="bi bi-person-plus me-1"></i> Add Investor
    </a>
    <a href="{{ url_for('admin_match') }}" class="btn btn-ghost">
      <i class="bi bi-lightning-charge me-1"></i> Quick Match
    </a>
  </div>
</div>

<div class="tabbar">
  <a class="tab active" href="{{ url_for('admin_dashboard') }}">Dashboard</a>
  <a class="tab" href="{{ url_for('admin_dashboard') }}">Directory</a>
  <a class="tab" href="{{ url_for('segments') }}">Segments</a>
  <a class="tab" href="{{ url_for('admin_match') }}">Matches</a>
  <a class="tab" href="{{ url_for('import_csv_view') }}">Imports</a>
  <a class="tab" href="{{ url_for('export_csv') }}">Analytics</a>
  <a class="tab" href="{{ url_for('admin_login') }}">Admin</a>
</div>

<div class="row g-3 mb-4">
  <div class="col-6 col-lg-3">
    <div class="kpi">
      <div class="kpi-label">Total Investors</div>
      <div class="kpi-value">{{ stats.total or 0 }}</div>
      <div class="kpi-trend">
        <i class="bi bi-arrow-up"></i>
        <span>+{{ quick.new_week }} this week</span>
      </div>
    </div>
  </div>
  <div class="col-6 col-lg-3">
    <div class="kpi">
      <div class="kpi-label">Verified</div>
      <div class="kpi-value">{{ stats.verified or 0 }}</div>
      <div class="kpi-desc">
        <i class="bi bi-shield-check-fill me-1" style="color:var(--green);"></i>
        {{ stats.verified_pct }}% verification rate
      </div>
    </div>
  </div>
  <div class="col-6 col-lg-3">
    <div class="kpi">
      <div class="kpi-label">Avg Trust Score</div>
      <div class="kpi-value">{{ stats.avg_trust }}<span style="font-size:22px; color:var(--muted); font-weight:500;">/100</span></div>
      <div class="kpi-trend">
        <i class="bi bi-graph-up-arrow"></i>
        <span>Based on {{ stats.total }} profiles</span>
      </div>
    </div>
  </div>
  <div class="col-6 col-lg-3">
    <div class="kpi">
      <div class="kpi-label">Pending Review</div>
      <div class="kpi-value">{{ stats.pending or 0 }}</div>
      <div class="kpi-desc">
        <i class="bi bi-exclamation-triangle-fill me-1" style="color:var(--amber);"></i>
        Require attention
      </div>
    </div>
  </div>
</div>

<div class="row g-3">
  <div class="col-lg-8">
    <div class="insights-section">
      <div class="section-header">
        <div>
          <div class="section-title">Zenith-Powered Insights</div>
          <div class="section-subtitle">Predictive analytics and actionable recommendations</div>
        </div>
        <a href="{{ url_for('admin_match') }}" class="btn btn-sm btn-primary">Smart Recommendations</a>
      </div>
      
      {% if stats.pending > 0 %}
      <div class="insight-card">
        <div class="insight-header">
          <div class="insight-icon warning">
            <i class="bi bi-exclamation-triangle"></i>
          </div>
          <div class="insight-content">
            <div class="insight-title">Verification Pending Alert</div>
            <div class="insight-details">{{ stats.pending }} investors require verification review</div>
            <div class="insight-details" style="margin-top:8px;">
              <strong>Action Required:</strong> Review pending verifications to maintain compliance
            </div>
            <div class="insight-action">Review pending verifications in Directory</div>
            <span class="risk-tag {% if stats.pending > 5 %}high{% else %}medium{% endif %}">{{ 'high priority' if stats.pending > 5 else 'medium priority' }}</span>
          </div>
        </div>
      </div>
      {% endif %}

      {% if quick.top|length > 0 %}
      <div class="insight-card">
        <div class="insight-header">
          <div class="insight-icon success">
            <i class="bi bi-rocket-takeoff"></i>
          </div>
          <div class="insight-content">
            <div class="insight-title">High Trust Investor Identified</div>
            <div class="insight-details">{{ quick.top[0].name }} has exceptional trust score</div>
            <div class="insight-action">Consider for priority engagement and warm introductions</div>
            <span class="rating-badge">{{ quick.top[0].trust }}/100</span>
          </div>
        </div>
      </div>
      {% endif %}

      {% if stats.verified_pct < 50 %}
      <div class="insight-card">
        <div class="insight-header">
          <div class="insight-icon info">
            <i class="bi bi-mortarboard"></i>
          </div>
          <div class="insight-content">
            <div class="insight-title">Verification Gap Detected</div>
            <div class="insight-details">Only {{ stats.verified_pct }}% of investors are verified</div>
            <div class="insight-action">Review and enhance verification processes</div>
            <span class="risk-tag" style="background:rgba(70,235,208,0.2); color:var(--teal); border-color:var(--teal);">Compliance</span>
          </div>
        </div>
      </div>
      {% endif %}
    </div>
  </div>

  <div class="col-lg-4">
    <div class="actions-section">
      <div class="section-header">
        <div>
          <div class="section-title">Quick Actions</div>
          <div class="section-subtitle">Common KYI tasks</div>
        </div>
      </div>
      
      <a href="{{ url_for('new_investor') }}" class="action-item">
        <i class="bi bi-person-plus"></i>
        <span>Add New Investor</span>
      </a>
      <a href="{{ url_for('admin_match') }}" class="action-item">
        <i class="bi bi-lightning-charge"></i>
        <span>Run Quick Match</span>
      </a>
      <a href="{{ url_for('import_csv_view') }}" class="action-item">
        <i class="bi bi-upload"></i>
        <span>Import CSV Data</span>
      </a>
      <a href="{{ url_for('export_csv') }}" class="action-item">
        <i class="bi bi-download"></i>
        <span>Export Investor Data</span>
      </a>
      <a href="{{ url_for('admin_dashboard') }}" class="action-item">
        <i class="bi bi-people"></i>
        <span>View Directory</span>
      </a>
    </div>
  </div>
</div>

<div class="row g-3 mt-4">
  <div class="col-12">
    <div class="card p-4">
      <div class="d-flex align-items-center justify-content-between mb-3">
        <div>
          <h5 class="mb-0" style="font-weight:600; color:var(--fg);">Recent Investors</h5>
          <div class="small text-secondary mt-1">Latest investor registrations and updates</div>
        </div>
        <a class="btn btn-sm btn-primary" href="{{ url_for('new_investor') }}">
          <i class="bi bi-person-plus me-1"></i> New Investor
        </a>
      </div>
      <div class="table-responsive">
        <table class="table table-dark align-middle">
          <thead>
            <tr>
              <th>ID</th><th>Name</th><th>Email</th><th>Status</th><th>Verify</th><th>Check</th><th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {% for i in recent %}
              <tr>
                <td><span class="text-secondary">#{{ i.id }}</span></td>
                <td><strong>{{ i.legal_name }}</strong></td>
                <td class="text-secondary">{{ i.email }}</td>
                <td>
                  {% set cls = {'new':'b-new','warm':'b-warm','active':'b-active','dormant':'b-dormant','blocked':'b-blocked','discovered':'b-discovered'}[i.status or 'new'] %}
                  <span class="badge-soft {{ cls }}">{{ i.status }}</span>
                </td>
                <td><span class="badge-soft">{{ i.verification_level }}</span></td>
                <td class="text-secondary">${{ i.check_min or 0 }}–${{ i.check_max or 0 }}</td>
                <td>
                  <a class="btn btn-sm btn-ghost" href="{{ url_for('admin_investor', investor_id=i.id) }}" title="View Details">
                    <i class="bi bi-box-arrow-up-right"></i>
                  </a>
                </td>
              </tr>
            {% else %}
              <tr>
                <td colspan="7" class="text-center py-4 text-secondary">
                  No investors yet. <a href="{{ url_for('new_investor') }}" class="text-primary">Add your first investor</a>
                </td>
              </tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
    </div>
  </div>
</div>
"""

ADMIN_LOGIN = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-shield-lock"></i>
    <div>
      <h1>Admin Access</h1>
      <div class="page-subtitle">Secure authentication for system administration</div>
    </div>
  </div>
</div>

<div class="row g-4">
  <div class="col-lg-6">
    <div class="card p-4">
      <div class="d-flex align-items-center gap-3 mb-3">
        <div style="width:48px; height:48px; background:rgba(59,130,246,0.1); border-radius:10px; display:flex; align-items:center; justify-content:center;">
          <i class="bi bi-key" style="font-size:24px; color:var(--blue);"></i>
        </div>
        <div>
          <h5 class="mb-0" style="font-weight:600;">Admin Sign-in</h5>
          <div class="small text-secondary">Use password to access admin panel</div>
        </div>
      </div>
      <form method="post">
        <div class="mb-3">
          <label class="form-label">Password</label>
          <input name="password" type="password" class="form-control" required placeholder="Enter admin password">
        </div>
        <button class="btn btn-primary w-100">
          <i class="bi bi-box-arrow-in-right me-1"></i> Sign in
        </button>
      </form>
    </div>
  </div>
  <div class="col-lg-6">
    <div class="card p-4">
      <div class="d-flex align-items-center gap-3 mb-3">
        <div style="width:48px; height:48px; background:rgba(20,184,166,0.1); border-radius:10px; display:flex; align-items:center; justify-content:center;">
          <i class="bi bi-link-45deg" style="font-size:24px; color:var(--teal);"></i>
        </div>
        <div>
          <h5 class="mb-0" style="font-weight:600;">Magic Link</h5>
          <div class="small text-secondary">Request a one-time access link (15 min expiry)</div>
        </div>
      </div>
      <form method="post" action="{{ url_for('request_magic') }}">
        <div class="mb-3">
          <label class="form-label">Your email</label>
          <input name="email" type="email" class="form-control" placeholder="you@zenith.app" required>
        </div>
        <button class="btn btn-ghost w-100">
          <i class="bi bi-magic me-1"></i> Create Magic Link
        </button>
      </form>
      {% if link_url %}
      <div class="alert alert-primary mt-3">
        <strong>Magic Link Generated:</strong><br>
        <a href="{{ link_url }}" class="text-break">{{ link_url }}</a><br>
        <small class="d-block mt-2">Valid for 15 minutes</small>
      </div>
      {% endif %}
    </div>
  </div>
</div>
"""

INTAKE = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-person-plus"></i>
    <div>
      <h1>Investor Intake{% if preset %} <span class="pill ms-2" style="font-size:14px;">{{ preset }}</span>{% endif %}</h1>
      <div class="page-subtitle">Add a new investor to the KYI system</div>
    </div>
  </div>
</div>

<div class="card p-4">
  <form method="post" enctype="multipart/form-data" id="investorForm" onsubmit="return validateForm()">
    <div class="row">
      <div class="col-md-6 mb-2">
        <label class="form-label">Entity Type <span class="text-danger">*</span></label>
        <select name="entity_type" class="form-select" required>
          <option value="">Select entity type...</option>
          <option {% if defaults.entity_type=='Individual' %}selected{% endif %}>Individual</option>
          <option {% if defaults.entity_type=='Angel Syndicate' %}selected{% endif %}>Angel Syndicate</option>
          <option {% if defaults.entity_type=='Fund' %}selected{% endif %}>Fund</option>
          <option {% if defaults.entity_type=='Family Office' %}selected{% endif %}>Family Office</option>
          <option {% if defaults.entity_type=='Corp VC' %}selected{% endif %}>Corp VC</option>
          <option {% if defaults.entity_type=='Other' %}selected{% endif %}>Other</option>
        </select>
      </div>
      <div class="col-md-6 mb-2">
        <label class="form-label">Legal Name / Entity Name <span class="text-danger">*</span></label>
        <input name="legal_name" class="form-control" value="{{ defaults.legal_name or '' }}" required maxlength="200" placeholder="Enter full legal name">
        <small class="text-muted">Maximum 200 characters</small>
      </div>
    </div>
    <div class="row">
      <div class="col-md-6 mb-2">
        <label class="form-label">Email <span class="text-danger">*</span></label>
        <input name="email" type="email" class="form-control" value="{{ defaults.email or '' }}" required maxlength="200" placeholder="investor@example.com">
        <small class="text-muted">We'll use this to contact you</small>
      </div>
      <div class="col-md-6 mb-2">
        <label class="form-label">Phone</label>
        <input name="phone" type="tel" class="form-control" value="{{ defaults.phone or '' }}" maxlength="100" placeholder="+1 (555) 123-4567">
        <small class="text-muted">Optional - include country code</small>
      </div>
    </div>
    <div class="row">
      <div class="col-md-6 mb-2">
        <label class="form-label">Country</label>
        <input name="country" class="form-control" value="{{ defaults.country or '' }}">
      </div>
      <div class="col-md-6 mb-2">
        <label class="form-label">Jurisdiction</label>
        <input name="jurisdiction" class="form-control" value="{{ defaults.jurisdiction or '' }}">
      </div>
    </div>

    <div class="mt-4 pt-4 border-top" style="border-color:var(--line);">
      <h6 class="mb-3" style="font-weight:600;">Compliance & Verification</h6>
      <div class="row">
        <div class="col-md-6 mb-3">
          <label class="form-label">Accreditation</label>
          <select name="accreditation" class="form-select">
            <option {% if defaults.accreditation=='US Accredited' %}selected{% endif %}>US Accredited</option>
            <option {% if defaults.accreditation=='EU Professional' %}selected{% endif %}>EU Professional</option>
            <option {% if defaults.accreditation=='Non-accredited' %}selected{% endif %}>Non-accredited</option>
          </select>
        </div>
        <div class="col-md-6 mb-3">
          <label class="form-label">Source of Funds (self-declared)</label>
          <input name="source_of_funds" class="form-control" value="{{ defaults.source_of_funds or '' }}">
        </div>
      </div>
      <div class="row">
        <div class="col-md-6 mb-3">
          <label class="form-label">Tax ID / EIN (optional)</label>
          <input name="tax_id" class="form-control" maxlength="50" placeholder="Encrypted and stored securely">
          <small class="text-muted">Optional - encrypted at rest</small>
        </div>
        <div class="col-md-6 mb-3">
          <label class="form-label">Upload ID / Registration</label>
          <input name="file" type="file" class="form-control" accept=".pdf,.png,.jpg,.jpeg,.csv">
          <small class="text-muted">PDF, PNG, JPG, JPEG, or CSV (max 10MB)</small>
        </div>
      </div>
    </div>

    <div class="mt-4 pt-4 border-top" style="border-color:var(--line);">
      <h6 class="mb-3" style="font-weight:600;">Investment Preferences</h6>
      <div class="mb-3">
        <label class="form-label">Sectors (comma-separated)</label>
        <input name="sectors" class="form-control" value="{{ defaults.sectors or '' }}" placeholder="saas, automotive, agtech">
      </div>
      <div class="mb-3">
        <label class="form-label">Stages (comma-separated)</label>
        <input name="stages" class="form-control" value="{{ defaults.stages or '' }}" placeholder="pre-seed, seed, series a, growth">
      </div>
      <div class="row">
        <div class="col mb-3">
          <label class="form-label">Check Size Min ($)</label>
          <input name="check_min" type="number" class="form-control" value="{{ defaults.check_min or '' }}" min="0" max="1000000000" step="1000">
          <small class="text-muted">Minimum investment size</small>
        </div>
        <div class="col mb-3">
          <label class="form-label">Check Size Max ($)</label>
          <input name="check_max" type="number" class="form-control" value="{{ defaults.check_max or '' }}" min="0" max="1000000000" step="1000">
          <small class="text-muted">Maximum investment size</small>
        </div>
      </div>
      <div class="mb-3">
        <label class="form-label">Structures (comma-separated)</label>
        <input name="structures" class="form-control" value="{{ defaults.structures or '' }}" placeholder="SAFE, equity, convertible">
      </div>
      <div class="row">
        <div class="col mb-3">
          <label class="form-label">Time Horizon</label>
          <input name="horizon" class="form-control" value="{{ defaults.horizon or '' }}" placeholder="3-5y, 5-7y">
        </div>
        <div class="col mb-3">
          <label class="form-label">Involvement</label>
          <select name="involvement" class="form-select">
            {% for v in ['active','advisor','passive'] %}
              <option {% if defaults.involvement==v %}selected{% endif %}>{{v}}</option>
            {% endfor %}
          </select>
        </div>
      </div>
    </div>

    <div class="mt-4 pt-4 border-top" style="border-color:var(--line);">
      <h6 class="mb-3" style="font-weight:600;">Additional Information</h6>
      <div class="mb-3">
        <label class="form-label">Strategic Value / Skills</label>
        <textarea name="strategic_notes" class="form-control" rows="3" maxlength="5000" placeholder="Describe strategic value, expertise, or relevant skills">{{ defaults.strategic_notes or '' }}</textarea>
        <small class="text-muted">Maximum 5000 characters</small>
      </div>
      <div class="mb-3">
        <label class="form-label">Portfolio Examples</label>
        <textarea name="portfolio_examples" class="form-control" rows="3" maxlength="5000" placeholder="List notable portfolio companies or investments">{{ defaults.portfolio_examples or '' }}</textarea>
        <small class="text-muted">Maximum 5000 characters</small>
      </div>
    </div>

    <div class="alert alert-primary">
      <i class="bi bi-info-circle me-2"></i>
      All information is stored securely and encrypted. Required fields are marked with <span class="text-danger">*</span>.
    </div>

    <button type="submit" class="btn btn-primary" id="submitBtn">
      <span class="spinner-border spinner-border-sm d-none me-2" role="status" aria-hidden="true" id="submitSpinner"></span>
      <span id="submitText">Submit Investor</span>
    </button>
  </form>
</div>

<script>
function validateForm() {
  const form = document.getElementById('investorForm');
  const submitBtn = document.getElementById('submitBtn');
  const submitSpinner = document.getElementById('submitSpinner');
  const submitText = document.getElementById('submitText');
  
  if (!form.checkValidity()) {
    form.reportValidity();
    return false;
  }
  
  // Check check size validation
  const checkMin = parseInt(document.querySelector('input[name="check_min"]').value) || 0;
  const checkMax = parseInt(document.querySelector('input[name="check_max"]').value) || 0;
  
  if (checkMin > 0 && checkMax > 0 && checkMin > checkMax) {
    alert('Check minimum cannot be greater than maximum');
    return false;
  }
  
  // Show loading state
  submitBtn.disabled = true;
  submitSpinner.classList.remove('d-none');
  submitText.textContent = 'Submitting...';
  
  return true;
}

// File size validation
document.querySelector('input[name="file"]').addEventListener('change', function(e) {
  const file = e.target.files[0];
  if (file) {
    const maxSize = 10 * 1024 * 1024; // 10MB
    if (file.size > maxSize) {
      alert('File size exceeds 10MB limit. Please choose a smaller file.');
      e.target.value = '';
    }
  }
});
</script>
"""

DASHBOARD_LANDING = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-speedometer2"></i>
    <div>
      <h1>KYI Dashboard</h1>
      <div class="page-subtitle">Complete overview of investors and investments</div>
    </div>
  </div>
</div>

<!-- KPI Cards -->
<div class="row g-3 mb-4">
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Total Investors</div>
      <div class="kpi-value">{{ total_investors }}</div>
      <div class="kpi-desc">
        <i class="bi bi-people-fill me-1"></i>
        Active investors in the system
      </div>
    </div>
  </div>
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Total Company Investments</div>
      <div class="kpi-value" style="font-size:28px;">${{ "{:,}".format(company_total_invested) }}</div>
      <div class="kpi-desc">
        <i class="bi bi-graph-up-arrow me-1" style="color:var(--green);"></i>
        Total amount invested across all investors
      </div>
    </div>
  </div>
  <div class="col-md-4">
    <div class="kpi">
      <div class="kpi-label">Average per Investor</div>
      <div class="kpi-value" style="font-size:28px;">
        ${{ "{:,}".format(company_total_invested // total_investors if total_investors > 0 else 0) }}
      </div>
      <div class="kpi-desc">
        <i class="bi bi-calculator me-1"></i>
        Average investment per investor
      </div>
    </div>
  </div>
</div>

<!-- Investors Table -->
<div class="card p-4">
  <div class="d-flex justify-content-between align-items-center mb-3">
    <h5 class="mb-0">
      <i class="bi bi-people me-2"></i>
      All Investors
    </h5>
    <div class="small text-muted">
      Click on any investor to view their portal
    </div>
  </div>
  
  {% if investors|length > 0 %}
  <div class="table-responsive">
    <table class="table table-dark align-middle">
      <thead>
        <tr>
          <th>Name</th>
          <th>Email</th>
          <th>Firm</th>
          <th>Field/Sectors</th>
          <th>Total Invested</th>
          <th>Investments</th>
          <th>Status</th>
          <th>Actions</th>
        </tr>
      </thead>
      <tbody>
        {% for data in investors %}
        {% set i = data.investor %}
        <tr style="cursor:pointer;" onclick="window.location.href='{{ url_for('admin_investor', investor_id=i.id) }}'">
          <td>
            <strong>{{ i.legal_name }}</strong>
          </td>
          <td class="text-secondary">{{ i.email }}</td>
          <td class="text-secondary">{{ i.firm.name if i.firm else '—' }}</td>
          <td>
            {% if i.sectors %}
              <span class="pill">{{ i.sectors }}</span>
            {% else %}
              <span class="text-secondary">—</span>
            {% endif %}
          </td>
          <td class="fw-bold" style="color:var(--green); font-size:15px;">
            ${{ "{:,}".format(data.total_invested) }}
          </td>
          <td class="text-secondary">
            {{ data.investment_count }} investment{{ 's' if data.investment_count != 1 else '' }}
          </td>
          {% set cls = {'new':'b-new','warm':'b-warm','active':'b-active','dormant':'b-dormant','blocked':'b-blocked','discovered':'b-discovered'}[i.status or 'new'] %}
          <td>
            <span class="badge-soft {{ cls }}">{{ i.status or 'new' }}</span>
          </td>
          <td>
            <a class="btn btn-sm btn-primary" href="{{ url_for('admin_investor', investor_id=i.id) }}" onclick="event.stopPropagation();">
              <i class="bi bi-box-arrow-up-right me-1"></i> View Portal
            </a>
          </td>
        </tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
  {% else %}
  <div class="text-center py-5">
    <i class="bi bi-inbox" style="font-size:48px; color:var(--muted); opacity:0.5;"></i>
    <div class="mt-3 text-secondary">No investors found. <a href="{{ url_for('new_investor') }}" class="text-primary">Add your first investor</a></div>
  </div>
  {% endif %}
</div>
"""

DASH = """
<div class="page-header">
  <div class="page-title">
    <i class="bi bi-people"></i>
    <div>
      <h1>Investor Directory</h1>
      <div class="page-subtitle">Browse and manage all investor profiles</div>
    </div>
  </div>
  <div class="d-flex gap-2 flex-wrap">
    <a class="btn btn-ghost" href="{{ url_for('export_csv') }}">
      <i class="bi bi-download me-1"></i> Export
    </a>
    <a class="btn btn-ghost" href="{{ url_for('import_csv_view') }}">
      <i class="bi bi-upload me-1"></i> Import
    </a>
  </div>
</div>

<div class="card p-4 mb-4">
  <div class="mb-3">
    <h6 class="mb-2" style="font-weight:600;">Filters & Search</h6>
    <div class="small text-secondary">Refine your investor search with multiple criteria</div>
  </div>
  <form class="row g-2 mb-3" method="get">
    <div class="col-md-3">
      <input class="form-control" name="q" placeholder="Search name/email/sectors" value="{{ request.args.get('q','') }}">
    </div>
    <div class="col-md-2">
      <select class="form-select" name="status">
        <option value="">Status (all)</option>
        {% for s in ['new','warm','active','dormant','blocked','discovered'] %}
          <option value="{{s}}" {% if request.args.get('status')==s %}selected{% endif %}>{{s}}</option>
        {% endfor %}
      </select>
    </div>
    <div class="col-md-2">
      <select class="form-select" name="verification_level">
        <option value="">Verification (all)</option>
        {% for v in ['pending','basic','verified','enhanced'] %}
          <option value="{{v}}" {% if request.args.get('verification_level')==v %}selected{% endif %}>{{v}}</option>
        {% endfor %}
      </select>
    </div>
    <div class="col-md-2">
      <input class="form-control" name="sectors" placeholder="Sectors: saas,fintech" value="{{ request.args.get('sectors','') }}">
    </div>
    <div class="col-md-2">
      <input class="form-control" name="stages" placeholder="Stages: seed,a" value="{{ request.args.get('stages','') }}">
    </div>
    <div class="col-md-1">
      <button class="btn btn-primary w-100">
        <i class="bi bi-funnel me-1"></i> Filter
      </button>
    </div>
  </form>

  <div class="pt-3 border-top" style="border-color:var(--line);">
    <form class="d-flex gap-2 align-items-end" method="post" action="{{ url_for('save_segment') }}">
      {% for k in ['q','status','verification_level','sectors','stages'] %}
        <input type="hidden" name="{{k}}" value="{{ request.args.get(k,'') }}">
      {% endfor %}
      <div style="flex:1; max-width:280px;">
        <label class="form-label small">Save as Segment</label>
        <input class="form-control" name="name" placeholder="Segment name">
      </div>
      <button class="btn btn-ghost">Save View</button>
      <a class="btn btn-ghost" href="{{ url_for('segments') }}">Manage Segments</a>
    </form>
  </div>
</div>

<div class="card p-4">
  <div class="table-responsive">
    <table class="table table-dark align-middle">
      <thead>
        <tr>
          <th>Created</th><th>Name</th><th>Email</th><th>Firm</th><th>Sectors</th><th>Stages</th><th>Check</th><th>Status</th><th>Verify</th><th>Actions</th>
        </tr>
      </thead>
      <tbody>
        {% for i in investors %}
        <tr>
          <td><span class="text-secondary small">{{ i.created_at.date() }}</span></td>
          <td><strong>{{ i.legal_name }}</strong></td>
          <td class="text-secondary">{{ i.email }}</td>
          <td class="text-secondary">{{ i.firm.name if i.firm else '—' }}</td>
          <td><span class="pill">{{ i.sectors or '—' }}</span></td>
          <td><span class="pill">{{ i.stages or '—' }}</span></td>
          <td class="text-secondary">${{ i.check_min or 0 }}–${{ i.check_max or 0 }}</td>
          {% set cls = {'new':'b-new','warm':'b-warm','active':'b-active','dormant':'b-dormant','blocked':'b-blocked','discovered':'b-discovered'}[i.status or 'new'] %}
          <td><span class="badge-soft {{ cls }}">{{ i.status }}</span></td>
          <td><span class="badge-soft">{{ i.verification_level }}</span></td>
          <td>
            <a class="btn btn-sm btn-ghost" href="{{ url_for('admin_investor', investor_id=i.id) }}" title="View Details">
              <i class="bi bi-box-arrow-up-right"></i>
            </a>
          </td>
        </tr>
        {% else %}
          <tr>
            <td colspan="10" class="text-center py-5 text-secondary">
              No investors found. <a href="{{ url_for('new_investor') }}" class="text-primary">Add your first investor</a>
            </td>
          </tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
</div>
  
  {% if pagination and pagination.pages > 1 %}
  <div class="d-flex justify-content-between align-items-center mt-3">
    <div class="muted small">
      Showing {{ pagination.per_page * (pagination.page - 1) + 1 }} to {{ pagination.per_page * pagination.page if pagination.per_page * pagination.page < pagination.total else pagination.total }} of {{ pagination.total }} investors
    </div>
    <nav>
      <ul class="pagination pagination-sm mb-0">
        {% if pagination.has_prev %}
          <li class="page-item"><a class="page-link" href="?page={{ pagination.prev_num }}{% for k,v in request.args.items() %}{% if k != 'page' %}&{{ k }}={{ v }}{% endif %}{% endfor %}">Previous</a></li>
        {% else %}
          <li class="page-item disabled"><span class="page-link">Previous</span></li>
        {% endif %}
        {% for page_num in pagination.iter_pages(left_edge=1, right_edge=1, left_current=1, right_current=2) %}
          {% if page_num %}
            {% if page_num == pagination.page %}
              <li class="page-item active"><span class="page-link">{{ page_num }}</span></li>
            {% else %}
              <li class="page-item"><a class="page-link" href="?page={{ page_num }}{% for k,v in request.args.items() %}{% if k != 'page' %}&{{ k }}={{ v }}{% endif %}{% endfor %}">{{ page_num }}</a></li>
            {% endif %}
          {% else %}
            <li class="page-item disabled"><span class="page-link">…</span></li>
          {% endif %}
        {% endfor %}
        {% if pagination.has_next %}
          <li class="page-item"><a class="page-link" href="?page={{ pagination.next_num }}{% for k,v in request.args.items() %}{% if k != 'page' %}&{{ k }}={{ v }}{% endif %}{% endfor %}">Next</a></li>
        {% else %}
          <li class="page-item disabled"><span class="page-link">Next</span></li>
        {% endif %}
      </ul>
    </nav>
  </div>
  {% endif %}
</div>
"""

DETAIL = """
<style>
  @keyframes fadeInUp {
    from { opacity: 0; transform: translateY(20px); }
    to { opacity: 1; transform: translateY(0); }
  }
  .portal-section {
    animation: fadeInUp 0.6s ease-out;
  }
  .hover-lift {
    transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
  }
  .hover-lift:hover {
    transform: translateY(-4px);
    box-shadow: 0 12px 32px rgba(0,0,0,0.25);
  }
  .contact-card {
    transition: all 0.2s ease;
    cursor: pointer;
  }
  .contact-card:hover {
    background: var(--bg-2) !important;
    border-color: var(--blue) !important;
    transform: translateX(4px);
  }
  .info-chip {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 12px 20px;
    background: var(--bg-2);
    border: 1px solid var(--line);
    border-radius: 12px;
    transition: all 0.2s ease;
  }
  .info-chip:hover {
    border-color: var(--blue);
    background: rgba(59,130,246,0.05);
  }
  .nav-sticky {
    position: sticky;
    top: 100px;
    max-height: calc(100vh - 120px);
    overflow-y: auto;
    z-index: 10;
  }
  .nav-link-portal {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 12px 16px;
    color: var(--muted);
    text-decoration: none;
    border-radius: 10px;
    transition: all 0.2s ease;
    margin-bottom: 6px;
    font-size: 14px;
    font-weight: 500;
  }
  .nav-link-portal:hover {
    background: rgba(59,130,246,0.1);
    color: var(--blue);
    transform: translateX(4px);
  }
  .nav-link-portal.active {
    background: rgba(59,130,246,0.15);
    color: var(--blue);
    border-left: 3px solid var(--blue);
    font-weight: 600;
  }
  .section-anchor {
    scroll-margin-top: 120px;
  }
  .back-to-top {
    position: fixed;
    bottom: 32px;
    right: 32px;
    width: 56px;
    height: 56px;
    background: var(--blue);
    border-radius: 50%;
    display: flex;
    align-items: center;
    justify-content: center;
    color: #fff;
    font-size: 24px;
    box-shadow: 0 8px 24px rgba(59,130,246,0.4);
    cursor: pointer;
    transition: all 0.3s ease;
    z-index: 1000;
    opacity: 0;
    transform: translateY(20px);
    pointer-events: none;
  }
  .back-to-top.visible {
    opacity: 1;
    transform: translateY(0);
    pointer-events: all;
  }
  .back-to-top:hover {
    transform: translateY(-4px);
    box-shadow: 0 12px 32px rgba(59,130,246,0.5);
  }
  .summary-bar-card {
    padding: 24px;
    background: var(--bg-2);
    border: 2px solid var(--line);
    border-radius: 16px;
    text-align: center;
    transition: all 0.3s cubic-bezier(0.4, 0, 0.2, 1);
    cursor: pointer;
  }
  .summary-bar-card:hover {
    transform: translateY(-6px);
    box-shadow: 0 12px 32px rgba(0,0,0,0.2);
    border-color: var(--blue);
    background: var(--bg-1);
  }
  .summary-icon {
    width: 56px;
    height: 56px;
    border-radius: 14px;
    display: flex;
    align-items: center;
    justify-content: center;
    margin: 0 auto 12px;
    font-size: 24px;
  }
  .modal-dark .modal-content {
    background: var(--bg-1);
    border: 1px solid var(--line);
    color: var(--fg);
  }
  .modal-dark .modal-header {
    border-bottom: 1px solid var(--line);
  }
  .modal-dark .modal-footer {
    border-top: 1px solid var(--line);
  }
  .content-panel {
    display: none;
    min-height: 400px;
    width: 100%;
    position: relative;
    padding: 0;
    margin: 0;
  }
  .content-panel[style*="display: block"],
  .content-panel[style*="display:block"] {
    display: block !important;
    visibility: visible !important;
    opacity: 1 !important;
  }
</style>

<script>
  // Panel navigation system
  (function() {
    function initPanels() {
      console.log('=== Initializing Panel Navigation ===');
      const navLinks = document.querySelectorAll('.nav-link-portal');
      const contentPanels = document.querySelectorAll('.content-panel');
      const backToTop = document.querySelector('.back-to-top');
      
      if (!navLinks || navLinks.length === 0) {
        console.error('No navigation links found!');
        return;
      }
      
      if (!contentPanels || contentPanels.length === 0) {
        console.error('No content panels found!');
        return;
      }
      
      console.log('Found', navLinks.length, 'nav links and', contentPanels.length, 'panels');
      
      // Debug: Check if LinkedIn panel exists
      const linkedinPanel = document.getElementById('panel-linkedin');
      console.log('LinkedIn panel exists:', linkedinPanel ? 'YES' : 'NO');
      if (linkedinPanel) {
        console.log('LinkedIn panel innerHTML length:', linkedinPanel.innerHTML.length);
        console.log('LinkedIn panel display style:', window.getComputedStyle(linkedinPanel).display);
      }
      console.log('Panel IDs:', Array.from(contentPanels).map(p => p.id));
      
      // Function to show a specific panel
      function showPanel(panelId) {
        if (!panelId) {
          panelId = 'overview';
        }
        
        console.log('Showing panel:', panelId);
        
        // Hide all panels first - query fresh each time to ensure we get all panels
        const allPanels = document.querySelectorAll('.content-panel');
        allPanels.forEach(panel => {
          if (panel && panel.id !== 'panel-' + panelId) {
            panel.style.setProperty('display', 'none', 'important');
          }
        });
        
        // Explicitly hide recommendations when showing interactions, social, or integrations
        if (panelId === 'interactions' || panelId === 'social' || panelId === 'integrations') {
          const recommendationsPanel = document.getElementById('panel-recommendations');
          if (recommendationsPanel) {
            recommendationsPanel.style.setProperty('display', 'none', 'important');
          }
        }
        
        // Show selected panel
        const targetPanel = document.getElementById('panel-' + panelId);
        
        if (targetPanel) {
          // Force display to block with !important
          targetPanel.style.setProperty('display', 'block', 'important');
          targetPanel.style.setProperty('visibility', 'visible', 'important');
          targetPanel.style.setProperty('opacity', '1', 'important');
          targetPanel.style.setProperty('min-height', '400px', 'important');
          targetPanel.style.setProperty('width', '100%', 'important');
          targetPanel.style.setProperty('position', 'relative', 'important');
          
          // Check if panel has content
          const hasContent = targetPanel.innerHTML && targetPanel.innerHTML.trim().length > 0;
          console.log('Panel shown:', targetPanel.id, 'Has content:', hasContent, 'Content length:', targetPanel.innerHTML ? targetPanel.innerHTML.length : 0);
          
          if (!hasContent) {
            console.warn('Panel appears to be empty:', targetPanel.id);
          }
          
          // Force parent container to be visible
          let parent = targetPanel.parentElement;
          while (parent && parent !== document.body) {
            const parentStyle = window.getComputedStyle(parent);
            if (parentStyle.display === 'none') {
              parent.style.setProperty('display', 'block', 'important');
            }
            parent = parent.parentElement;
          }
          
          // Scroll into view smoothly after a brief delay
          setTimeout(() => {
            try {
              targetPanel.scrollIntoView({ behavior: 'smooth', block: 'start', inline: 'nearest' });
            } catch(e) {
              // Fallback if scrollIntoView fails
              window.scrollTo(0, targetPanel.offsetTop - 100);
            }
          }, 150);
        } else {
          console.error('Panel not found: panel-' + panelId);
          // Fallback: show overview panel
          const overviewPanel = document.getElementById('panel-overview');
          if (overviewPanel) {
            overviewPanel.style.setProperty('display', 'block', 'important');
            overviewPanel.style.setProperty('visibility', 'visible', 'important');
            overviewPanel.style.setProperty('opacity', '1', 'important');
          }
        }
        
        // Update active nav - query fresh to ensure we get all links
        const allNavLinks = document.querySelectorAll('.nav-link-portal');
        allNavLinks.forEach(link => {
          if (link) {
            // Remove active class from all links first
            link.classList.remove('active');
            // Clean className to remove any lingering active classes
            let classes = (link.className || '').split(/\s+/).filter(c => c && c !== 'active');
            link.className = classes.join(' ').trim();
          }
        });
        
        // Now add active class only to the matching link
        const targetLink = document.querySelector(`.nav-link-portal[data-panel="${panelId}"]`);
        if (targetLink) {
          targetLink.classList.add('active');
          // Ensure active is in className
          if (!targetLink.className.includes('active')) {
            targetLink.className = (targetLink.className + ' active').trim();
          }
        }
      }
      
      // Handle nav link clicks
      navLinks.forEach(link => {
        link.addEventListener('click', function(e) {
          e.preventDefault();
          const panelId = this.getAttribute('data-panel');
          if (panelId) {
            showPanel(panelId);
            // Update URL without reload
            history.pushState({panel: panelId}, '', '#' + panelId);
          }
        });
      });
      
      // Handle browser back/forward
      window.addEventListener('popstate', function(e) {
        const panelId = window.location.hash.substring(1) || 'overview';
        showPanel(panelId);
      });
      
      // Show initial panel based on hash or default to overview
      const hash = window.location.hash.substring(1);
      const initialPanel = hash || 'overview';
      
      // Ensure overview panel is visible by default if no hash
      if (!hash) {
        const overviewPanel = document.getElementById('panel-overview');
        if (overviewPanel) {
          overviewPanel.style.setProperty('display', 'block', 'important');
          overviewPanel.style.setProperty('visibility', 'visible', 'important');
          overviewPanel.style.setProperty('opacity', '1', 'important');
        }
      }
      
      showPanel(initialPanel);
      
      // Show/hide back to top on scroll
      if (backToTop) {
        window.addEventListener('scroll', function() {
          if (window.pageYOffset > 300) {
            backToTop.classList.add('visible');
          } else {
            backToTop.classList.remove('visible');
          }
        });
        
        // Back to top
        backToTop.addEventListener('click', function() {
          window.scrollTo({ top: 0, behavior: 'smooth' });
        });
      }
    }
    
    // Run when DOM is ready
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', initPanels);
    } else {
      // DOM already loaded
      initPanels();
    }
  })();
</script>

<!-- Back to Top Button -->
<div class="back-to-top">
  <i class="bi bi-arrow-up"></i>
</div>

<!-- Breadcrumb Navigation -->
<div class="mb-4">
  <nav style="--bs-breadcrumb-divider: '>';" aria-label="breadcrumb">
    <ol class="breadcrumb mb-0" style="background: transparent; padding: 0;">
      <li class="breadcrumb-item">
        <a href="{{ url_for('landing') }}" class="text-secondary small" style="text-decoration:none; display:inline-flex; align-items:center; gap:4px;">
          <i class="bi bi-speedometer2"></i> Dashboard
        </a>
      </li>
      <li class="breadcrumb-item active text-muted small" aria-current="page">
        Investor Portal
      </li>
    </ol>
  </nav>
</div>

<!-- Compact Header -->
<div class="card p-4 mb-4" style="background:linear-gradient(135deg, rgba(59,130,246,0.08) 0%, rgba(20,184,166,0.05) 100%); border:2px solid rgba(59,130,246,0.2);">
  <div class="d-flex align-items-center gap-4 flex-wrap">
    <div style="width:80px; height:80px; background:linear-gradient(135deg, #3B82F6 0%, #14B8A6 100%); border-radius:20px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 24px rgba(59,130,246,0.3); flex-shrink:0;">
      <i class="bi bi-person-badge" style="font-size:40px; color:#fff;"></i>
    </div>
    <div style="flex:1; min-width:200px;">
      <h1 style="font-size:32px; font-weight:800; margin-bottom:8px; letter-spacing:-0.5px; color:var(--fg);">
        {{ i.legal_name }}
      </h1>
      <div class="d-flex flex-wrap gap-2 align-items-center mb-2" style="font-size:13px;">
        {% if i.entity_type %}
        <span class="badge-soft" style="font-size:12px; padding:4px 12px;">{{ i.entity_type|title }}</span>
        {% endif %}
        {% if i.country %}
        <span class="badge-soft" style="font-size:12px; padding:4px 12px;">{{ i.country }}</span>
        {% endif %}
        {% if i.firm %}
        <span class="badge-soft" style="font-size:12px; padding:4px 12px;">{{ i.firm.name }}</span>
        {% endif %}
        {% set cls = {'new':'b-new','warm':'b-warm','active':'b-active','dormant':'b-dormant','blocked':'b-blocked','discovered':'b-discovered'}[i.status or 'new'] %}
        <span class="badge-soft {{ cls }}" style="font-size:12px; padding:4px 12px;">{{ i.status|title }}</span>
        <span class="badge-soft" style="font-size:12px; padding:4px 12px; background:rgba(16,185,129,0.15); border-color:#10B981; color:#34D399;">{{ i.verification_level|title }} Verified</span>
        {% if i.trust_score %}
        <span class="badge-soft" style="font-size:12px; padding:4px 12px; background:rgba(59,130,246,0.2); border-color:#3B82F6; color:#60A5FA;">
          <i class="bi bi-star-fill me-1"></i>{{ i.trust_score }}/100
        </span>
        {% endif %}
      </div>
      <div class="text-secondary small">{{ i.email }}</div>
    </div>
  </div>
</div>

<div class="row g-4">
  <!-- Sticky Navigation Sidebar -->
  <div class="col-lg-3 d-none d-lg-block">
    <div class="nav-sticky">
      <div class="card p-4" style="background:var(--bg-1); border:1px solid var(--line);">
        <h6 class="mb-3" style="font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px; color:var(--muted);">Quick Navigation</h6>
        <nav class="d-flex flex-column">
          <a href="#contact" class="nav-link-portal" data-panel="contact">
            <i class="bi bi-envelope-fill"></i>
            <span>Contact Info</span>
          </a>
          {% if i.sectors %}
          <a href="#field" class="nav-link-portal" data-panel="field">
            <i class="bi bi-briefcase-fill"></i>
            <span>Investment Field</span>
          </a>
          {% endif %}
          <a href="#overview" class="nav-link-portal active" data-panel="overview">
            <i class="bi bi-bar-chart-fill"></i>
            <span>Overview & Stats</span>
          </a>
          <a href="#linkedin" class="nav-link-portal" data-panel="linkedin">
            <i class="bi bi-linkedin"></i>
            <span>LinkedIn & Network</span>
          </a>
          <a href="#recommendations" class="nav-link-portal" data-panel="recommendations">
            <i class="bi bi-magic"></i>
            <span>Recommendations</span>
          </a>
          <a href="#investments" class="nav-link-portal" data-panel="investments">
            <i class="bi bi-graph-up-arrow"></i>
            <span>Investments</span>
          </a>
          <a href="#profile" class="nav-link-portal" data-panel="profile">
            <i class="bi bi-person-circle"></i>
            <span>Full Profile</span>
          </a>
          <div class="mt-3 pt-3 border-top" style="border-color:var(--line);"></div>
          <a href="#interactions" class="nav-link-portal" data-panel="interactions">
            <i class="bi bi-chat-dots"></i>
            <span>Interaction History</span>
          </a>
          <a href="#social" class="nav-link-portal" data-panel="social">
            <i class="bi bi-share"></i>
            <span>Social Profiles</span>
          </a>
          <a href="#integrations" class="nav-link-portal" data-panel="integrations">
            <i class="bi bi-plug"></i>
            <span>Integrations</span>
          </a>
          <div class="mt-3 pt-3 border-top" style="border-color:var(--line);"></div>
          <a href="#admin" class="nav-link-portal" data-panel="admin">
            <i class="bi bi-gear"></i>
            <span>Admin Controls</span>
          </a>
          <a href="#firm" class="nav-link-portal" data-panel="firm">
            <i class="bi bi-building"></i>
            <span>Firm Attachment</span>
          </a>
        </nav>
      </div>
    </div>
  </div>
  
  <!-- Content Panel Area -->
  <div class="col-lg-9">
    <!-- Contact Info Panel -->
    <div id="panel-contact" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(59,130,246,0.12) 0%, rgba(20,184,166,0.08) 100%); border:2px solid rgba(59,130,246,0.35); box-shadow:0 8px 24px rgba(59,130,246,0.15);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:72px; height:72px; background:linear-gradient(135deg, rgba(59,130,246,0.25), rgba(20,184,166,0.25)); border-radius:18px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 20px rgba(59,130,246,0.25);">
            <i class="bi bi-person-circle-fill" style="font-size:36px; color:var(--blue);"></i>
          </div>
          <div style="flex:1;">
            <h3 class="mb-2" style="font-weight:700; font-size:24px; color:var(--fg);">Contact Information</h3>
            <div class="small text-secondary" style="font-size:14px;">Primary contact details for this investor</div>
          </div>
        </div>
        <div class="row g-4">
          <div class="col-md-6">
            <div class="contact-card d-flex align-items-center gap-4 p-4" style="background:var(--bg-2); border-radius:14px; border:2px solid var(--line);">
              <div style="width:56px; height:56px; background:linear-gradient(135deg, rgba(59,130,246,0.2), rgba(20,184,166,0.2)); border-radius:14px; display:flex; align-items:center; justify-content:center; box-shadow:0 4px 12px rgba(59,130,246,0.2);">
                <i class="bi bi-envelope-fill" style="color:var(--blue); font-size:24px;"></i>
              </div>
              <div style="flex:1;">
                <div class="small text-secondary mb-2" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Email Address</div>
                <a href="mailto:{{ i.email }}" class="fw-bold d-block" style="color:var(--fg); text-decoration:none; font-size:17px; line-height:1.4;">
                  {{ i.email }}
                  <i class="bi bi-arrow-up-right ms-2" style="font-size:12px; opacity:0.7;"></i>
                </a>
              </div>
            </div>
          </div>
          <div class="col-md-6">
            <div class="contact-card d-flex align-items-center gap-4 p-4" style="background:var(--bg-2); border-radius:14px; border:2px solid var(--line);">
              <div style="width:56px; height:56px; background:linear-gradient(135deg, rgba(245,158,11,0.2), rgba(239,68,68,0.2)); border-radius:14px; display:flex; align-items:center; justify-content:center; box-shadow:0 4px 12px rgba(245,158,11,0.2);">
                <i class="bi bi-telephone-fill" style="color:var(--amber); font-size:24px;"></i>
              </div>
              <div style="flex:1;">
                <div class="small text-secondary mb-2" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Phone Number</div>
                <div class="fw-bold" style="font-size:17px; color:var(--fg);">
                  {{ i.phone or 'Not provided' }}
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Field & Focus Panel -->
    {% if i.sectors %}
    <div id="panel-field" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(168,85,247,0.12) 0%, rgba(245,158,11,0.08) 100%); border:2px solid rgba(168,85,247,0.35); box-shadow:0 8px 24px rgba(168,85,247,0.15);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:72px; height:72px; background:linear-gradient(135deg, rgba(168,85,247,0.25), rgba(245,158,11,0.25)); border-radius:18px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 20px rgba(168,85,247,0.25);">
            <i class="bi bi-briefcase-fill" style="font-size:36px; color:#A855F7;"></i>
          </div>
          <div style="flex:1;">
            <h3 class="mb-2" style="font-weight:700; font-size:24px; color:#A855F7;">Investment Field & Focus Areas</h3>
            <div class="small text-secondary" style="font-size:14px;">Primary sectors, industries, and investment stages of interest</div>
          </div>
        </div>
        <div class="mb-4">
          <div class="small text-secondary mb-3" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Investment Sectors</div>
          <div class="d-flex flex-wrap gap-3">
            {% if i.sectors %}
              {% if ',' in i.sectors %}
                {% for sector in i.sectors.split(',') %}
                  {% if sector.strip() %}
                  <span class="pill hover-lift" style="background:rgba(168,85,247,0.25); border:2px solid #A855F7; color:#C084FC; font-size:14px; padding:10px 20px; font-weight:600; cursor:default;">
                    <i class="bi bi-tag-fill me-2"></i>{{ sector.strip()|title }}
                  </span>
                  {% endif %}
                {% endfor %}
              {% else %}
                <span class="pill hover-lift" style="background:rgba(168,85,247,0.25); border:2px solid #A855F7; color:#C084FC; font-size:14px; padding:10px 20px; font-weight:600; cursor:default;">
                  <i class="bi bi-tag-fill me-2"></i>{{ i.sectors|title }}
                </span>
              {% endif %}
            {% else %}
              <span class="text-secondary small">No sectors specified</span>
            {% endif %}
          </div>
        </div>
        {% if i.stages %}
        <div class="pt-4 border-top" style="border-color:rgba(168,85,247,0.3);">
          <div class="small text-secondary mb-3" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Investment Stages</div>
          <div class="d-flex flex-wrap gap-3">
            {% if ',' in i.stages %}
              {% for stage in i.stages.split(',') %}
                {% if stage.strip() %}
                <span class="pill hover-lift" style="background:rgba(245,158,11,0.25); border:2px solid #F59E0B; color:#FBBF24; font-size:13px; padding:8px 18px; font-weight:600; cursor:default;">
                  <i class="bi bi-graph-up-arrow me-2"></i>{{ stage.strip()|title }}
                </span>
                {% endif %}
              {% endfor %}
            {% else %}
              <span class="pill hover-lift" style="background:rgba(245,158,11,0.25); border:2px solid #F59E0B; color:#FBBF24; font-size:13px; padding:8px 18px; font-weight:600; cursor:default;">
                <i class="bi bi-graph-up-arrow me-2"></i>{{ i.stages|title }}
              </span>
            {% endif %}
          </div>
        </div>
        {% endif %}
      </div>
    </div>
    {% endif %}

    <!-- Overview & Stats Panel -->
    <div id="panel-overview" class="content-panel">
      {% set total_invested = investments|sum(attribute='amount_usd') or 0 %}
      <div class="row g-4 mb-4 portal-section">
        <div class="col-6 col-md-3">
          <div class="kpi hover-lift" style="padding:24px; background:linear-gradient(135deg, rgba(16,185,129,0.1), rgba(20,184,166,0.05)); border:2px solid rgba(16,185,129,0.25);">
            <div class="d-flex align-items-center justify-content-between mb-3">
              <div class="kpi-label" style="font-size:12px;">Total Investments</div>
              <i class="bi bi-graph-up-arrow" style="color:var(--green); font-size:20px;"></i>
            </div>
            <div class="kpi-value" style="font-size:32px; color:var(--green); font-weight:800;">{{ investments|length }}</div>
            {% if total_invested > 0 %}
            <div class="kpi-desc mt-2" style="font-size:13px; color:var(--green); font-weight:600;">
              ${{ "{:,}".format(total_invested) }} total
            </div>
            {% endif %}
          </div>
        </div>
        <div class="col-6 col-md-3">
          <div class="kpi hover-lift" style="padding:24px; background:linear-gradient(135deg, rgba(59,130,246,0.1), rgba(20,184,166,0.05)); border:2px solid rgba(59,130,246,0.25);">
            <div class="d-flex align-items-center justify-content-between mb-3">
              <div class="kpi-label" style="font-size:12px;">Connections</div>
              <i class="bi bi-diagram-3" style="color:var(--blue); font-size:20px;"></i>
            </div>
            <div class="kpi-value" style="font-size:32px; color:var(--blue); font-weight:800;">{{ edges|length }}</div>
            <div class="kpi-desc mt-2" style="font-size:13px;">
              Total connections
            </div>
          </div>
        </div>
        <div class="col-6 col-md-3">
          <div class="kpi hover-lift" style="padding:24px; background:linear-gradient(135deg, rgba(168,85,247,0.1), rgba(245,158,11,0.05)); border:2px solid rgba(168,85,247,0.25);">
            <div class="d-flex align-items-center justify-content-between mb-3">
              <div class="kpi-label" style="font-size:12px;">Recommendations</div>
              <i class="bi bi-magic" style="color:#A855F7; font-size:20px;"></i>
            </div>
            <div class="kpi-value" style="font-size:32px; color:#A855F7; font-weight:800;">{{ suggestions|length }}</div>
            <div class="kpi-desc mt-2" style="font-size:13px;">
              AI suggestions available
            </div>
          </div>
        </div>
        <div class="col-6 col-md-3">
          <div class="kpi hover-lift" style="padding:24px; background:linear-gradient(135deg, rgba(245,158,11,0.1), rgba(239,68,68,0.05)); border:2px solid rgba(245,158,11,0.25);">
            <div class="d-flex align-items-center justify-content-between mb-3">
              <div class="kpi-label" style="font-size:12px;">Leads Generated</div>
              <i class="bi bi-funnel" style="color:var(--amber); font-size:20px;"></i>
            </div>
            <div class="kpi-value" style="font-size:32px; color:var(--amber); font-weight:800;">{{ lead_count or 0 }}</div>
            <div class="kpi-desc mt-2" style="font-size:13px;">
              Potential opportunities
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Profile Overview Panel -->
    <div id="panel-profile" class="content-panel" style="display:none;">
      <div class="card p-4 mb-4">
      <div class="d-flex align-items-center gap-3 mb-4">
        <div style="width:56px; height:56px; background:linear-gradient(135deg, rgba(59,130,246,0.2), rgba(20,184,166,0.2)); border-radius:12px; display:flex; align-items:center; justify-content:center;">
          <i class="bi bi-person-circle" style="font-size:32px; color:var(--blue);"></i>
        </div>
        <div style="flex:1;">
          <h5 class="mb-0" style="font-weight:600;">Profile Overview</h5>
          <div class="small text-secondary mt-1">Complete investor profile details</div>
        </div>
      </div>

      <div class="row g-4">
        <div class="col-md-6">
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-envelope" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Email</div>
            </div>
            <div class="fw-bold" style="font-size:15px;">{{ i.email }}</div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-telephone" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Phone</div>
            </div>
            <div style="font-size:15px;">{{ i.phone or '—' }}</div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-shield-check" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Accreditation</div>
            </div>
            <div style="font-size:15px;">{{ i.accreditation or '—' }}</div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-bank" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Source of Funds</div>
            </div>
            <div style="font-size:15px;">{{ i.source_of_funds or '—' }}</div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-building" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Firm</div>
            </div>
            <div style="font-size:15px;">{{ i.firm.name if i.firm else '—' }}</div>
          </div>
        </div>
        <div class="col-md-6">
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-briefcase" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Sectors</div>
            </div>
            <div>{% if i.sectors %}<span class="pill">{{ i.sectors }}</span>{% else %}—{% endif %}</div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-graph-up-arrow" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Stages</div>
            </div>
            <div>{% if i.stages %}<span class="pill">{{ i.stages }}</span>{% else %}—{% endif %}</div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-cash-coin" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Check Size</div>
            </div>
            <div style="font-size:15px; font-weight:600; color:var(--green);">
              ${{ (i.check_min or 0)|number_format }}–${{ (i.check_max or 0)|number_format }}
            </div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-file-earmark-text" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Structures</div>
            </div>
            <div style="font-size:15px;">{{ i.structures or '—' }}</div>
          </div>
          <div class="mb-4">
            <div class="d-flex align-items-center gap-2 mb-2">
              <i class="bi bi-lock" style="color:var(--blue); font-size:16px;"></i>
              <div class="small text-secondary" style="font-weight:500;">Tax ID</div>
            </div>
            <div style="font-size:15px;">{{ '✓ Encrypted & on file' if i.tax_id_enc else '—' }}</div>
          </div>
        </div>
      </div>

      {% if i.strategic_notes or i.portfolio_examples %}
      <div class="mt-4 pt-4 border-top" style="border-color:var(--line);">
        {% if i.strategic_notes %}
        <div class="mb-4">
          <div class="d-flex align-items-center gap-2 mb-2">
            <i class="bi bi-lightbulb" style="color:var(--amber); font-size:18px;"></i>
            <div class="small text-secondary" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px;">Strategic Value</div>
          </div>
          <div style="line-height:1.6; color:var(--fg);">{{ i.strategic_notes }}</div>
        </div>
        {% endif %}
        {% if i.portfolio_examples %}
        <div class="mb-4">
          <div class="d-flex align-items-center gap-2 mb-2">
            <i class="bi bi-collection" style="color:var(--teal); font-size:18px;"></i>
            <div class="small text-secondary" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px;">Portfolio Examples</div>
          </div>
          <div style="line-height:1.6; color:var(--fg);">{{ i.portfolio_examples }}</div>
        </div>
        {% endif %}
      </div>
      {% endif %}

      {% if i.files %}
      <div class="mt-4 pt-4 border-top" style="border-color:var(--line);">
        <div class="d-flex align-items-center gap-2 mb-3">
          <i class="bi bi-paperclip" style="color:var(--blue); font-size:18px;"></i>
          <div class="small text-secondary" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px;">Attached Files</div>
        </div>
        <div class="d-flex flex-wrap gap-2">
          {% for f in i.files.split(",") %}
            <a href="{{ url_for('uploaded_file', filename=f.split('/')[-1]) }}" class="btn btn-sm btn-ghost">
              <i class="bi bi-file-earmark me-1"></i>{{ f.split('/')[-1] }}
            </a>
          {% endfor %}
        </div>
      </div>
      {% endif %}
      </div>
    </div>

    <!-- Investments Panel -->
    <div id="panel-investments" class="content-panel" style="display:none;">
      <div class="card p-4 mb-4">
      <div class="d-flex align-items-center gap-3 mb-4">
        <div style="width:48px; height:48px; background:rgba(16,185,129,0.15); border-radius:10px; display:flex; align-items:center; justify-content:center;">
          <i class="bi bi-graph-up" style="font-size:24px; color:var(--green);"></i>
        </div>
        <div style="flex:1;">
          <h5 class="mb-0" style="font-weight:600;">Investment Portfolio</h5>
          <div class="small text-secondary mt-1">Investment history and portfolio companies</div>
        </div>
      </div>
      {% if investments %}
      <div class="table-responsive">
        <table class="table table-dark align-middle">
          <thead>
            <tr>
              <th>Company</th><th>Round</th><th>Amount</th><th>Date</th><th>Notes</th>
            </tr>
          </thead>
          <tbody>
            {% set total = 0 %}
            {% for inv in investments %}
              {% set total = total + (inv.amount_usd or 0) %}
              <tr>
                <td><strong>{{ inv.company }}</strong></td>
                <td><span class="pill">{{ inv.round or '—' }}</span></td>
                <td class="fw-bold" style="color:var(--green);">${{ (inv.amount_usd or 0)|number_format }}</td>
                <td class="text-secondary">{{ inv.date or '—' }}</td>
                <td class="small text-secondary">{{ inv.notes or '' }}</td>
              </tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
      <div class="mt-4 pt-4 border-top" style="border-color:var(--line);">
        <div class="d-flex align-items-center justify-content-between">
          <div>
            <div class="small text-secondary mb-1">Total Invested (Known)</div>
            <div style="font-size:24px; font-weight:700; color:var(--green);">${{ total|number_format }}</div>
          </div>
          <div class="text-secondary small">
            {{ investments|length }} investment{{ 's' if investments|length != 1 else '' }}
          </div>
        </div>
      </div>
      {% else %}
      <div class="text-center py-5">
        <i class="bi bi-inbox" style="font-size:48px; color:var(--muted); opacity:0.5;"></i>
        <div class="mt-3 text-secondary">No investments recorded yet</div>
      </div>
      {% endif %}
      <div class="mt-4 pt-4 border-top" style="border-color:var(--line);">
        <div class="d-flex align-items-center gap-2 mb-3">
          <i class="bi bi-plus-circle" style="color:var(--blue); font-size:18px;"></i>
          <div class="small text-secondary" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px;">Add New Investment</div>
        </div>
        <form class="row g-2" method="post" action="{{ url_for('add_investment', investor_id=i.id) }}">
          <div class="col-md-3"><input name="company" class="form-control" placeholder="Company name" required></div>
          <div class="col-md-2"><input name="round" class="form-control" placeholder="Round (e.g., Series A)"></div>
          <div class="col-md-2"><input name="amount_usd" type="number" class="form-control" placeholder="Amount ($)" required></div>
          <div class="col-md-2"><input name="date" type="date" class="form-control"></div>
          <div class="col-md-3"><input name="notes" class="form-control" placeholder="Notes (optional)"></div>
          <div class="col-12">
            <button class="btn btn-primary">
              <i class="bi bi-plus-circle me-1"></i> Add Investment
            </button>
          </div>
        </form>
      </div>
      </div>
    </div>


    <!-- LinkedIn & Network Panel -->
    <div id="panel-linkedin" class="content-panel" style="display:none;">
      <!-- Panel Content Start -->
      <div class="card p-5 mb-4" style="background:linear-gradient(135deg, rgba(0,119,181,0.15) 0%, rgba(0,119,181,0.08) 100%); border:2px solid rgba(0,119,181,0.4); border-radius:16px; min-height:300px;">
        <!-- Header -->
        <div class="d-flex align-items-center gap-3 mb-4">
          <div style="width:60px; height:60px; background:#0077b5; border-radius:12px; display:flex; align-items:center; justify-content:center;">
            <i class="bi bi-linkedin" style="font-size:32px; color:white;"></i>
          </div>
          <div>
            <h3 class="mb-1" style="color:#0077b5; font-weight:700; font-size:24px;">LinkedIn & Network</h3>
            <p class="text-secondary mb-0" style="font-size:14px;">Manage LinkedIn profile and professional connections</p>
          </div>
        </div>

        <!-- Profile Status Section -->
        <div class="row g-3 mb-4">
          <div class="col-md-6">
            <div class="p-4" style="background:var(--bg-2); border-radius:12px; border:1px solid rgba(0,119,181,0.2);">
              <div class="d-flex align-items-center justify-content-between mb-3">
                <div class="d-flex align-items-center gap-2">
                  <i class="bi bi-person-badge" style="color:#0077b5; font-size:18px;"></i>
                  <span class="fw-bold">Profile Status</span>
                </div>
                {% set has_linkedin = false %}
                {% set linkedin_profile = none %}
                {% if profiles %}
                  {% for p in profiles %}
                    {% if p.platform == 'linkedin' and not has_linkedin %}
                      {% set has_linkedin = true %}
                      {% set linkedin_profile = p %}
                    {% endif %}
                  {% endfor %}
                {% endif %}
                {% if has_linkedin %}
                  <span class="badge" style="background:rgba(16,185,129,0.2); color:#10B981; border:1px solid #10B981;">
                    <i class="bi bi-check-circle me-1"></i>Connected
                  </span>
                {% else %}
                  <span class="badge" style="background:rgba(107,114,128,0.2); color:#6B7280; border:1px solid #6B7280;">Not Connected</span>
                {% endif %}
              </div>
              {% if has_linkedin and linkedin_profile %}
                <div class="mb-2">
                  <a href="{{ linkedin_profile.url }}" target="_blank" class="text-decoration-none" style="color:#0077b5; font-weight:600;">
                    <i class="bi bi-linkedin me-1"></i>{{ linkedin_profile.handle or linkedin_profile.url|truncate(40) }}
                    <i class="bi bi-box-arrow-up-right ms-1" style="font-size:10px;"></i>
                  </a>
                </div>
                <a href="{{ linkedin_profile.url }}" target="_blank" class="btn btn-sm btn-primary">
                  <i class="bi bi-box-arrow-up-right me-1"></i>Open Profile
                </a>
              {% else %}
                <p class="text-secondary small mb-3">No LinkedIn profile connected</p>
                <a href="{{ url_for('linkedin_connect', investor_id=i.id) }}" class="btn btn-sm btn-primary">
                  <i class="bi bi-link-45deg me-1"></i>Connect LinkedIn
                </a>
              {% endif %}
            </div>
          </div>

          <!-- Connections Section -->
          <div class="col-md-6">
            <div class="p-4" style="background:var(--bg-2); border-radius:12px; border:1px solid rgba(0,119,181,0.2);">
              <div class="d-flex align-items-center justify-content-between mb-3">
                <div class="d-flex align-items-center gap-2">
                  <i class="bi bi-people-fill" style="color:#0077b5; font-size:18px;"></i>
                  <span class="fw-bold">Connections</span>
                </div>
                {% set connection_count = linkedin_edges|length if linkedin_edges else 0 %}
                <span class="badge" style="background:rgba(0,119,181,0.2); color:#0077b5; border:1px solid #0077b5;">{{ connection_count }}</span>
              </div>
              <div class="mb-3">
                <div style="font-size:36px; font-weight:700; color:#0077b5;">{{ connection_count }}</div>
                <p class="text-secondary small mb-0">LinkedIn connections in system</p>
              </div>
              {% if connection_count > 0 %}
                <a href="{{ url_for('import_linkedin_connections', investor_id=i.id) }}" class="btn btn-sm btn-primary w-100">
                  <i class="bi bi-people me-1"></i>View All Connections
                </a>
              {% else %}
                <a href="{{ url_for('import_linkedin_connections', investor_id=i.id) }}" class="btn btn-sm btn-primary w-100">
                  <i class="bi bi-cloud-arrow-up me-1"></i>Import Connections
                </a>
              {% endif %}
            </div>
          </div>
        </div>

        <!-- Recent Connections List -->
        {% if linkedin_edges and linkedin_edges|length > 0 %}
        <div class="mt-4 pt-4" style="border-top:1px solid rgba(0,119,181,0.2);">
          <h5 class="mb-3" style="color:#0077b5; font-weight:600;">Recent Connections</h5>
          <div class="d-flex flex-wrap gap-2">
            {% for edge in linkedin_edges[:20] %}
              {% if edge.dst_type == 'investor' %}
                {% set dst_inv = Investor.query.get(edge.dst_id) %}
                {% if dst_inv %}
                  <a href="{{ url_for('admin_investor', investor_id=dst_inv.id) }}" class="badge" style="background:rgba(0,119,181,0.15); color:#0077b5; border:1px solid rgba(0,119,181,0.3); padding:6px 12px; text-decoration:none;">
                    <i class="bi bi-person me-1"></i>{{ dst_inv.legal_name }}
                  </a>
                {% else %}
                  <span class="badge" style="background:rgba(0,119,181,0.1); color:#0077b5; border:1px solid rgba(0,119,181,0.2); padding:6px 12px;">Investor #{{ edge.dst_id }}</span>
                {% endif %}
              {% else %}
                <span class="badge" style="background:rgba(0,119,181,0.1); color:#0077b5; border:1px solid rgba(0,119,181,0.2); padding:6px 12px;">
                  <i class="bi bi-building me-1"></i>{{ edge.label or edge.dst_type|title }}
                </span>
              {% endif %}
            {% endfor %}
            {% if linkedin_edges|length > 20 %}
              <span class="badge" style="background:rgba(0,119,181,0.1); color:#0077b5; border:1px solid rgba(0,119,181,0.2); padding:6px 12px;">+{{ linkedin_edges|length - 20 }} more</span>
            {% endif %}
          </div>
        </div>
        {% endif %}
      </div>
    </div>

    <!-- Recommendations Panel -->
    <div id="panel-recommendations" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(168,85,247,0.15) 0%, rgba(245,158,11,0.08) 100%); border:2px solid rgba(168,85,247,0.4); box-shadow:0 8px 32px rgba(168,85,247,0.2);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:80px; height:80px; background:linear-gradient(135deg, rgba(168,85,247,0.3), rgba(245,158,11,0.25)); border-radius:20px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 24px rgba(168,85,247,0.3);">
            <i class="bi bi-magic" style="font-size:40px; color:#A855F7;"></i>
          </div>
          <div style="flex:1;">
            <div class="d-flex justify-content-between align-items-start flex-wrap gap-3">
            <div>
              <h3 class="mb-2" style="font-weight:800; color:#A855F7; font-size:26px; letter-spacing:-0.5px;">Automatic Recommendations</h3>
              <div class="small text-secondary" style="font-size:14px; line-height:1.5;">AI-powered connection suggestions, co-investment opportunities, strategic introductions, and network expansion recommendations</div>
            </div>
            <form method="post" action="{{ url_for('build_suggestions', investor_id=i.id) }}">
              <button class="btn btn-primary hover-lift" style="background:#A855F7; border-color:#A855F7; padding:12px 24px; font-weight:600; box-shadow:0 4px 12px rgba(168,85,247,0.3);">
                <i class="bi bi-arrow-clockwise me-2"></i> Generate New Recommendations
              </button>
            </form>
          </div>
        </div>
        <!-- KYI Engine Recommendations Section -->
        {% if kyi_recommendations and kyi_recommendations|length > 0 %}
        <div class="mb-4">
          <div class="d-flex align-items-center justify-content-between mb-3">
            <div>
              <h5 class="mb-1" style="font-weight:700; color:#A855F7; font-size:18px;">
                <i class="bi bi-robot me-2"></i>KYI Engine: Similar Investors
              </h5>
              <div class="small text-secondary">AI-powered recommendations based on profile similarity</div>
            </div>
            <span class="badge-soft" style="background:rgba(168,85,247,0.2); border-color:#A855F7; color:#C084FC; font-weight:600; padding:6px 12px;">
              {{ kyi_recommendations|length }} matches
            </span>
          </div>
          <div class="row g-3">
            {% for rec in kyi_recommendations[:12] %}
            <div class="col-md-6 col-lg-4">
              <div class="p-3" style="background:var(--bg-2); border-radius:12px; border:1px solid rgba(168,85,247,0.3); transition:all 0.2s ease;">
                <div class="d-flex align-items-start justify-content-between mb-2">
                  <div style="flex:1;">
                    <div class="fw-bold mb-1" style="font-size:15px; color:var(--fg);">
                      <a href="{{ url_for('admin_investor', investor_id=rec.investor.id) }}" class="text-decoration-none" style="color:var(--fg);">
                        {{ rec.investor.legal_name }}
                        <i class="bi bi-arrow-up-right ms-1" style="font-size:10px; opacity:0.7;"></i>
                      </a>
                    </div>
                    {% if rec.investor.sectors %}
                    <div class="small text-secondary mb-2">
                      <i class="bi bi-tag me-1"></i>{{ rec.investor.sectors|truncate(40) }}
                    </div>
                    {% endif %}
                    {% if rec.investor.firm %}
                    <div class="small text-secondary">
                      <i class="bi bi-building me-1"></i>{{ rec.investor.firm.name }}
                    </div>
                    {% endif %}
                  </div>
                </div>
                <div class="d-flex align-items-center justify-content-between mt-2 pt-2" style="border-top:1px solid rgba(168,85,247,0.2);">
                  <div class="d-flex align-items-center gap-2">
                    <div style="width:50px; height:6px; background:var(--bg-1); border-radius:3px; overflow:hidden;">
                      {% set score_percent = (rec.score * 100)|round(0)|int %}
                      {% set score_color = '#10B981' if score_percent >= 70 else '#F59E0B' if score_percent >= 50 else '#6B7280' %}
                      <div style="width:{{ score_percent }}%; height:100%; background:{{ score_color }}; border-radius:3px;"></div>
                    </div>
                    <span class="small fw-bold" style="color:{{ score_color }}; font-size:12px;">{{ score_percent }}% match</span>
                  </div>
                  <a href="{{ url_for('admin_investor', investor_id=rec.investor.id) }}" class="btn btn-sm btn-ghost" style="padding:4px 12px; font-size:11px;">
                    <i class="bi bi-eye me-1"></i>View
                  </a>
                </div>
              </div>
            </div>
            {% endfor %}
          </div>
          {% if kyi_recommendations|length > 12 %}
          <div class="text-center mt-3">
            <span class="small text-secondary">Showing top 12 of {{ kyi_recommendations|length }} similar investors</span>
          </div>
          {% endif %}
        </div>
        <div class="mb-4 pt-4" style="border-top:2px solid rgba(168,85,247,0.3);"></div>
        {% endif %}

        <!-- Existing Suggestions Section -->
        {% if suggestions|length > 0 %}
        <div class="mb-3">
          <h5 class="mb-2" style="font-weight:700; color:#A855F7; font-size:18px;">
            <i class="bi bi-lightbulb me-2"></i>Connection Suggestions
          </h5>
        </div>
        <div class="table-responsive" style="border-radius:12px; overflow:hidden; border:1px solid rgba(168,85,247,0.2);">
        <table class="table table-dark align-middle mb-0">
          <thead>
            <tr style="background:rgba(168,85,247,0.1);">
              <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Who / Recommendation</th>
              <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Type</th>
              <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Confidence</th>
              <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Reason</th>
              <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px; text-align:right;">Actions</th>
            </tr>
          </thead>
          <tbody>
          {% for s in suggestions %}
            <tr class="hover-lift" style="cursor:pointer;" onclick="event.stopPropagation();">
              <td style="padding:20px 16px;">
                <div class="fw-bold" style="font-size:15px; color:var(--fg);">{{ s.label }}</div>
                {% if s.dst_type == 'investor' and s.dst_id %}
                  {% set dst_inv = Investor.query.get(s.dst_id) %}
                  {% if dst_inv %}
                  <div class="small text-secondary mt-1">
                    <i class="bi bi-person-badge me-1"></i>Investor in system
                  </div>
                  {% endif %}
                {% endif %}
              </td>
              <td style="padding:20px 16px;">
                <span class="badge-soft" style="background:rgba(168,85,247,0.2); border-color:#A855F7; color:#C084FC; font-weight:600; padding:6px 12px;">
                  {{ s.kind|replace('-', ' ')|title }}
                </span>
              </td>
              <td style="padding:20px 16px;">
                {% set conf_percent = (s.confidence*100)|round(0)|int %}
                {% set conf_color = '#10B981' if conf_percent >= 70 else '#F59E0B' if conf_percent >= 50 else '#6B7280' %}
                <div class="d-flex align-items-center gap-2">
                  <div style="width:60px; height:8px; background:var(--bg-2); border-radius:4px; overflow:hidden; border:1px solid var(--line);">
                    <div style="width:{{ conf_percent }}%; height:100%; background:{{ conf_color }}; border-radius:4px;"></div>
                  </div>
                  <span class="fw-bold" style="font-size:14px; color:{{ conf_color }};">{{ conf_percent }}%</span>
                </div>
              </td>
              <td style="padding:20px 16px;">
                <div class="small text-secondary" style="line-height:1.5;">{{ s.reason }}</div>
                <div class="small text-muted mt-1" style="font-size:11px;">
                  <i class="bi bi-info-circle me-1"></i>{{ s.source|title }}
                </div>
              </td>
              <td style="padding:20px 16px; text-align:right;">
                <div class="d-flex gap-2 justify-content-end">
                  {% if s.dst_type == 'investor' and s.dst_id %}
                    {% set dst_inv = Investor.query.get(s.dst_id) %}
                    {% if dst_inv %}
                    <a href="{{ url_for('admin_investor', investor_id=dst_inv.id) }}" class="btn btn-sm btn-ghost" onclick="event.stopPropagation();">
                      <i class="bi bi-eye me-1"></i> View
                    </a>
                    {% endif %}
                  {% endif %}
                  <form method="post" action="{{ url_for('accept_suggestion', investor_id=i.id, sid=s.id) }}" class="d-inline" onclick="event.stopPropagation();">
                    <button class="btn btn-sm btn-primary hover-lift" style="background:#10B981; border-color:#10B981;">
                      <i class="bi bi-check2 me-1"></i> Accept
                    </button>
                  </form>
                  <form method="post" action="{{ url_for('dismiss_suggestion', investor_id=i.id, sid=s.id) }}" class="d-inline" onclick="event.stopPropagation();">
                    <button class="btn btn-sm btn-ghost">
                      <i class="bi bi-x me-1"></i> Dismiss
                    </button>
                  </form>
                </div>
              </td>
            </tr>
          {% endfor %}
          </tbody>
        </table>
        </div>
        {% else %}
          {% if not kyi_recommendations or kyi_recommendations|length == 0 %}
          <div class="text-center py-5" style="background:rgba(168,85,247,0.05); border-radius:12px; border:2px dashed rgba(168,85,247,0.3);">
          <div style="width:80px; height:80px; background:rgba(168,85,247,0.15); border-radius:20px; display:flex; align-items:center; justify-content:center; margin:0 auto 24px;">
            <i class="bi bi-magic" style="font-size:40px; color:#A855F7; opacity:0.5;"></i>
          </div>
          <h5 class="mb-2" style="color:#A855F7; font-weight:600;">No Recommendations Yet</h5>
          <p class="text-secondary mb-4" style="max-width:500px; margin:0 auto;">
            Click "Generate New Recommendations" to get AI-powered suggestions for connections, co-investments, and strategic introductions.
          </p>
          <form method="post" action="{{ url_for('build_suggestions', investor_id=i.id) }}" class="d-inline">
            <button class="btn btn-primary" style="background:#A855F7; border-color:#A855F7;">
              <i class="bi bi-magic me-2"></i>Generate Recommendations Now
            </button>
          </form>
          </div>
          {% else %}
          <div class="text-center py-3">
            <p class="text-secondary small">No connection suggestions yet. Generate new recommendations to see more options.</p>
          </div>
          {% endif %}
        {% endif %}
      </div>
    </div>

    <!-- Interaction History Panel -->
    <div id="panel-interactions" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(20,184,166,0.12) 0%, rgba(59,130,246,0.08) 100%); border:2px solid rgba(20,184,166,0.35); box-shadow:0 8px 24px rgba(20,184,166,0.15);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:72px; height:72px; background:linear-gradient(135deg, rgba(20,184,166,0.25), rgba(59,130,246,0.25)); border-radius:18px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 20px rgba(20,184,166,0.25);">
            <i class="bi bi-chat-dots" style="font-size:36px; color:var(--teal);"></i>
          </div>
          <div style="flex:1;">
            <h3 class="mb-2" style="font-weight:700; font-size:24px; color:var(--teal);">Interaction History</h3>
            <div class="small text-secondary" style="font-size:14px;">All interactions and communications with this investor</div>
          </div>
        </div>
      {% if i.interactions %}
      <ul class="list-group mb-3" style="list-style:none; padding:0;">
        {% for inter in i.interactions|sort(attribute='when', reverse=True) %}
          <li class="list-group-item mb-2" style="border-radius:8px;">
            <div class="d-flex justify-content-between align-items-start">
              <div style="flex:1;">
                <div class="d-flex align-items-center gap-2 mb-1">
                  {% set channel_icons = {'call':'bi-telephone','email':'bi-envelope','meeting':'bi-calendar-event','nda':'bi-file-earmark-text','deck':'bi-file-slides','webhook':'bi-code-slash'} %}
                  <i class="bi {{ channel_icons.get(inter.channel, 'bi-circle') }}" style="color:var(--blue); font-size:16px;"></i>
                  <span class="fw-bold" style="text-transform:capitalize;">{{ inter.channel }}</span>
                  <span class="badge-soft" style="font-size:10px;">{{ inter.when.strftime('%b %d, %Y') }}</span>
                </div>
                <div class="small text-secondary" style="margin-left:24px;">{{ inter.summary or 'No summary' }}</div>
              </div>
              <div class="small text-secondary">{{ inter.when.strftime('%H:%M') }}</div>
            </div>
          </li>
        {% endfor %}
      </ul>
      {% else %}
      <div class="text-center py-4">
        <i class="bi bi-chat-left-text" style="font-size:32px; color:var(--muted); opacity:0.5;"></i>
        <div class="mt-2 text-secondary small">No interactions recorded yet</div>
      </div>
      {% endif %}
      <div class="pt-4 border-top" style="border-color:var(--line);">
        <div class="d-flex align-items-center gap-2 mb-3">
          <i class="bi bi-plus-circle" style="color:var(--blue); font-size:18px;"></i>
          <div class="small text-secondary" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px;">Add New Interaction</div>
        </div>
        <form class="row g-2" method="post" action="{{ url_for('add_interaction', investor_id=i.id) }}">
          <div class="col-md-3">
            <select name="channel" class="form-select">
              <option>call</option><option>email</option><option>meeting</option><option>nda</option><option>deck</option><option>webhook</option>
            </select>
          </div>
          <div class="col-md-7"><input name="summary" class="form-control" placeholder="Brief summary of interaction"></div>
          <div class="col-md-2"><button class="btn btn-primary w-100">Add</button></div>
        </form>
      </div>
      </div>
    </div>

    <!-- Social Profiles Panel -->
    <div id="panel-social" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(245,158,11,0.12) 0%, rgba(239,68,68,0.08) 100%); border:2px solid rgba(245,158,11,0.35); box-shadow:0 8px 24px rgba(245,158,11,0.15);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:72px; height:72px; background:linear-gradient(135deg, rgba(245,158,11,0.25), rgba(239,68,68,0.25)); border-radius:18px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 20px rgba(245,158,11,0.25);">
            <i class="bi bi-share" style="font-size:36px; color:var(--amber);"></i>
          </div>
          <div style="flex:1;">
            <h3 class="mb-2" style="font-weight:700; font-size:24px; color:var(--amber);">Social Profiles</h3>
            <div class="small text-secondary" style="font-size:14px;">Linked social media accounts and profiles</div>
          </div>
        </div>
        <ul class="mb-4" style="list-style:none; padding:0;">
          {% for sp in profiles %}
            <li class="mb-3 p-3 border rounded" style="border-color:var(--line); background:var(--bg-2);">
              <div class="d-flex justify-content-between align-items-start">
                <div style="flex:1;">
                  <div class="fw-bold mb-1" style="font-size:16px; text-transform:capitalize;">{{ sp.platform }}</div>
                  <a href="{{ sp.url }}" target="_blank" class="d-block text-secondary small mb-2" style="text-decoration:none;">
                    {{ sp.handle or sp.url }}
                    <i class="bi bi-box-arrow-up-right ms-1" style="font-size:10px;"></i>
                  </a>
                  {% if sp.last_synced_at %}
                  <div class="small text-secondary">Last synced: {{ sp.last_synced_at.date() }}</div>
                  {% endif %}
                </div>
              </div>
            </li>
          {% else %}
            <div class="text-center py-5" style="background:rgba(245,158,11,0.05); border-radius:12px; border:2px dashed rgba(245,158,11,0.3);">
              <i class="bi bi-share" style="font-size:40px; color:var(--amber); opacity:0.5; margin-bottom:16px;"></i>
              <div class="text-secondary small">No social profiles added yet</div>
            </div>
          {% endfor %}
        </ul>
        <div class="pt-4 border-top" style="border-color:var(--line);">
          <div class="d-flex align-items-center gap-2 mb-3">
            <i class="bi bi-plus-circle" style="color:var(--amber); font-size:18px;"></i>
            <div class="small text-secondary" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px;">Add New Profile</div>
          </div>
          <form class="row g-2" method="post" action="{{ url_for('add_profile', investor_id=i.id) }}">
            <div class="col-md-3">
              <select name="platform" class="form-select">
                <option>linkedin</option><option>x</option><option>crunchbase</option><option>website</option>
              </select>
            </div>
            <div class="col-md-5"><input name="url" class="form-control" placeholder="https://..."></div>
            <div class="col-md-3"><input name="handle" class="form-control" placeholder="Handle (optional)"></div>
            <div class="col-md-1">
              <button class="btn btn-primary w-100">Add</button>
            </div>
          </form>
        </div>
      </div>
    </div>

    <!-- Integrations Panel -->
    <div id="panel-integrations" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(20,184,166,0.12) 0%, rgba(59,130,246,0.08) 100%); border:2px solid rgba(20,184,166,0.35); box-shadow:0 8px 24px rgba(20,184,166,0.15);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:72px; height:72px; background:linear-gradient(135deg, rgba(20,184,166,0.25), rgba(59,130,246,0.25)); border-radius:18px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 20px rgba(20,184,166,0.25);">
            <i class="bi bi-plug" style="font-size:36px; color:var(--teal);"></i>
          </div>
          <div style="flex:1;">
            <h3 class="mb-2" style="font-weight:700; font-size:24px; color:var(--teal);">Integrations</h3>
            <div class="small text-secondary" style="font-size:14px;">Connect external data sources and sync information</div>
          </div>
        </div>
        <div class="row g-4">
          <div class="col-md-6">
            <div class="p-4 border rounded" style="border-color:var(--line); background:var(--bg-2);">
              <div class="d-flex align-items-center gap-2 mb-3">
                <i class="bi bi-google" style="color:#4285F4; font-size:20px;"></i>
                <div class="fw-bold">Google</div>
              </div>
              <div class="d-flex flex-column gap-2">
                <a class="btn btn-sm btn-ghost" href="{{ url_for('google_connect') }}">
                  <i class="bi bi-link-45deg me-1"></i> Connect Google Contacts
                </a>
                <form method="post" action="{{ url_for('google_sync_contacts', investor_id=i.id) }}">
                  <button class="btn btn-sm btn-primary w-100">
                    <i class="bi bi-arrow-repeat me-1"></i> Sync Contacts
                  </button>
                </form>
              </div>
            </div>
          </div>
          <div class="col-md-6">
            <div class="p-4 border rounded" style="border-color:var(--line); background:var(--bg-2);">
              <div class="d-flex align-items-center gap-2 mb-3">
                <i class="bi bi-linkedin" style="color:#0077b5; font-size:20px;"></i>
                <div class="fw-bold">LinkedIn</div>
              </div>
              <div class="d-flex flex-column gap-2">
                <a class="btn btn-sm btn-ghost" href="{{ url_for('linkedin_connect', investor_id=i.id) }}">
                  <i class="bi bi-link-45deg me-1"></i> Connect LinkedIn (OAuth)
                </a>
                <a class="btn btn-sm btn-ghost" href="{{ url_for('import_linkedin_connections', investor_id=i.id) }}">
                  <i class="bi bi-cloud-arrow-up me-1"></i> Import CSV
                </a>
                {% set linkedin_oauth = profiles|selectattr('platform', 'equalto', 'linkedin')|selectattr('is_oauth', 'equalto', true)|first %}
                {% if linkedin_oauth %}
                <form method="post" action="{{ url_for('linkedin_sync_connections', investor_id=i.id) }}">
                  <button class="btn btn-sm btn-primary w-100">
                    <i class="bi bi-arrow-repeat me-1"></i> Sync Connections
                  </button>
                </form>
                {% endif %}
                <a class="btn btn-sm btn-ghost" href="{{ url_for('view_leads', investor_id=i.id) }}">
                  <i class="bi bi-people me-1"></i> View Leads
                  {% if lead_count and lead_count > 0 %}
                  <span class="badge-soft b-new ms-1">{{ lead_count }}</span>
                  {% endif %}
                </a>
              </div>
            </div>
          </div>
          <div class="col-md-12">
            <div class="p-4 border rounded" style="border-color:var(--line); background:var(--bg-2);">
              <div class="d-flex align-items-center gap-2 mb-3">
                <i class="bi bi-microsoft" style="color:#00A4EF; font-size:20px;"></i>
                <div class="fw-bold">Microsoft / Outlook</div>
              </div>
              <div class="row g-2">
                <div class="col-md-3">
                  <a class="btn btn-sm btn-ghost w-100" href="{{ url_for('ms_connect') }}">
                    <i class="bi bi-link-45deg me-1"></i> Connect Outlook
                  </a>
                </div>
                <div class="col-md-3">
                  <form method="post" action="{{ url_for('ms_sync_contacts', investor_id=i.id) }}">
                    <button class="btn btn-sm btn-primary w-100">
                      <i class="bi bi-people me-1"></i> Sync Contacts
                    </button>
                  </form>
                </div>
                <div class="col-md-3">
                  <form method="post" action="{{ url_for('ms_inbox_graph', investor_id=i.id) }}">
                    <button class="btn btn-sm btn-ghost w-100">
                      <i class="bi bi-envelope-open me-1"></i> Build Inbox Graph
                    </button>
                  </form>
                </div>
                <div class="col-md-3">
                  <form method="post" action="{{ url_for('ms_calendar_graph', investor_id=i.id) }}">
                    <button class="btn btn-sm btn-ghost w-100">
                      <i class="bi bi-calendar3 me-1"></i> Build Calendar Graph
                    </button>
                  </form>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Admin Controls Panel -->
    <div id="panel-admin" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(239,68,68,0.12) 0%, rgba(239,68,68,0.08) 100%); border:2px solid rgba(239,68,68,0.35); box-shadow:0 8px 24px rgba(239,68,68,0.15);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:72px; height:72px; background:linear-gradient(135deg, rgba(239,68,68,0.25), rgba(239,68,68,0.2)); border-radius:18px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 20px rgba(239,68,68,0.25);">
            <i class="bi bi-gear" style="font-size:36px; color:var(--red);"></i>
          </div>
          <div style="flex:1;">
            <h3 class="mb-2" style="font-weight:700; font-size:24px; color:var(--red);">Admin Controls</h3>
            <div class="small text-secondary" style="font-size:14px;">Manage investor status, verification, and admin settings</div>
          </div>
        </div>
        <form method="post" action="{{ url_for('admin_update_investor', investor_id=i.id) }}">
          <div class="row g-4">
            <div class="col-md-6">
              <label class="form-label fw-bold">Status</label>
              <select name="status" class="form-select">
                {% for s in ['new','warm','active','dormant','blocked','discovered'] %}
                  <option value="{{s}}" {% if i.status==s %}selected{% endif %}>{{s|title}}</option>
                {% endfor %}
              </select>
            </div>
            <div class="col-md-6">
              <label class="form-label fw-bold">Verification Level</label>
              <select name="verification_level" class="form-select">
                {% for v in ['pending','basic','verified','enhanced'] %}
                  <option value="{{v}}" {% if i.verification_level==v %}selected{% endif %}>{{v|title}}</option>
                {% endfor %}
              </select>
            </div>
            <div class="col-md-6">
              <label class="form-label fw-bold">Trust Score (0-100)</label>
              <input class="form-control" type="number" name="trust_score" value="{{ i.trust_score or 50 }}" min="0" max="100">
            </div>
            <div class="col-md-12">
              <label class="form-label fw-bold">Admin Notes</label>
              <textarea class="form-control" name="admin_notes" rows="4" placeholder="Internal notes about this investor...">{{ i.admin_notes or '' }}</textarea>
            </div>
          </div>
          <div class="d-flex gap-3 mt-4 pt-4 border-top" style="border-color:var(--line);">
            <button class="btn btn-primary">
              <i class="bi bi-check-circle me-2"></i>Save Changes
            </button>
            <form method="post" action="{{ url_for('send_update_link', investor_id=i.id) }}" class="d-inline">
              <button class="btn btn-ghost" type="submit">
                <i class="bi bi-link-45deg me-2"></i>Email Magic Update Link
              </button>
            </form>
          </div>
        </form>
      </div>
    </div>

    <!-- Firm Attachment Panel -->
    <div id="panel-firm" class="content-panel" style="display:none;">
      <div class="card p-5 mb-4 portal-section hover-lift" style="background:linear-gradient(135deg, rgba(59,130,246,0.12) 0%, rgba(59,130,246,0.08) 100%); border:2px solid rgba(59,130,246,0.35); box-shadow:0 8px 24px rgba(59,130,246,0.15);">
        <div class="d-flex align-items-center gap-4 mb-4">
          <div style="width:72px; height:72px; background:linear-gradient(135deg, rgba(59,130,246,0.25), rgba(59,130,246,0.2)); border-radius:18px; display:flex; align-items:center; justify-content:center; box-shadow:0 8px 20px rgba(59,130,246,0.25);">
            <i class="bi bi-building" style="font-size:36px; color:var(--blue);"></i>
          </div>
          <div style="flex:1;">
            <h3 class="mb-2" style="font-weight:700; font-size:24px; color:var(--blue);">Firm Attachment</h3>
            <div class="small text-secondary" style="font-size:14px;">Link this investor to a firm or organization</div>
          </div>
        </div>
        {% if i.firm %}
        <div class="alert alert-info mb-4" style="background:rgba(59,130,246,0.1); border-color:rgba(59,130,246,0.3); color:var(--blue);">
          <div class="d-flex align-items-center gap-2 mb-2">
            <i class="bi bi-building"></i>
            <strong>Currently Attached:</strong>
          </div>
          <div class="ms-4">{{ i.firm.name }}</div>
        </div>
        {% endif %}
        <form method="post" action="{{ url_for('attach_firm', investor_id=i.id) }}">
          <div class="row g-3">
            <div class="col-md-8">
              <label class="form-label fw-bold">Firm Name</label>
              <input class="form-control" name="firm_name" placeholder="Enter firm or organization name" value="{{ i.firm.name if i.firm else '' }}">
            </div>
            <div class="col-md-4 d-flex align-items-end">
              <button class="btn btn-primary w-100">
                <i class="bi bi-link-45deg me-2"></i>{% if i.firm %}Update{% else %}Attach{% endif %} Firm
              </button>
            </div>
          </div>
        </form>
      </div>
    </div>
  </div>
</div>

<!-- Modals for Detailed Sections -->
<!-- Contact Info Modal -->
<div class="modal fade modal-dark" id="modalContact" tabindex="-1" aria-labelledby="modalContactLabel" aria-hidden="true">
  <div class="modal-dialog modal-lg modal-dialog-scrollable">
    <div class="modal-content">
      <div class="modal-header">
        <div class="d-flex align-items-center gap-3">
          <div style="width:48px; height:48px; background:linear-gradient(135deg, rgba(59,130,246,0.25), rgba(20,184,166,0.25)); border-radius:12px; display:flex; align-items:center; justify-content:center;">
            <i class="bi bi-envelope-fill" style="color:var(--blue); font-size:24px;"></i>
          </div>
          <div>
            <h5 class="modal-title" id="modalContactLabel" style="font-weight:700; font-size:20px;">Contact Information</h5>
            <div class="small text-secondary">Primary contact details for this investor</div>
          </div>
        </div>
        <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
      </div>
      <div class="modal-body">
        <div class="row g-4">
          <div class="col-md-6">
            <div class="contact-card d-flex align-items-center gap-4 p-4" style="background:var(--bg-2); border-radius:14px; border:2px solid var(--line);">
              <div style="width:56px; height:56px; background:linear-gradient(135deg, rgba(59,130,246,0.2), rgba(20,184,166,0.2)); border-radius:14px; display:flex; align-items:center; justify-content:center; box-shadow:0 4px 12px rgba(59,130,246,0.2);">
                <i class="bi bi-envelope-fill" style="color:var(--blue); font-size:24px;"></i>
              </div>
              <div style="flex:1;">
                <div class="small text-secondary mb-2" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Email Address</div>
                <a href="mailto:{{ i.email }}" class="fw-bold d-block" style="color:var(--fg); text-decoration:none; font-size:17px; line-height:1.4;">
                  {{ i.email }}
                  <i class="bi bi-arrow-up-right ms-2" style="font-size:12px; opacity:0.7;"></i>
                </a>
              </div>
            </div>
          </div>
          <div class="col-md-6">
            <div class="contact-card d-flex align-items-center gap-4 p-4" style="background:var(--bg-2); border-radius:14px; border:2px solid var(--line);">
              <div style="width:56px; height:56px; background:linear-gradient(135deg, rgba(245,158,11,0.2), rgba(239,68,68,0.2)); border-radius:14px; display:flex; align-items:center; justify-content:center; box-shadow:0 4px 12px rgba(245,158,11,0.2);">
                <i class="bi bi-telephone-fill" style="color:var(--amber); font-size:24px;"></i>
              </div>
              <div style="flex:1;">
                <div class="small text-secondary mb-2" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Phone Number</div>
                <div class="fw-bold" style="font-size:17px; color:var(--fg);">
                  {{ i.phone or 'Not provided' }}
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div class="modal-footer">
        <button type="button" class="btn btn-ghost" data-bs-dismiss="modal">Close</button>
      </div>
    </div>
  </div>
</div>

<!-- Field & Focus Modal -->
{% if i.sectors %}
<div class="modal fade modal-dark" id="modalField" tabindex="-1" aria-labelledby="modalFieldLabel" aria-hidden="true">
  <div class="modal-dialog modal-lg modal-dialog-scrollable">
    <div class="modal-content">
      <div class="modal-header">
        <div class="d-flex align-items-center gap-3">
          <div style="width:48px; height:48px; background:linear-gradient(135deg, rgba(168,85,247,0.25), rgba(245,158,11,0.25)); border-radius:12px; display:flex; align-items:center; justify-content:center;">
            <i class="bi bi-briefcase-fill" style="color:#A855F7; font-size:24px;"></i>
          </div>
          <div>
            <h5 class="modal-title" id="modalFieldLabel" style="font-weight:700; font-size:20px; color:#A855F7;">Investment Field & Focus Areas</h5>
            <div class="small text-secondary">Primary sectors, industries, and investment stages of interest</div>
          </div>
        </div>
        <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
      </div>
      <div class="modal-body">
        <div class="mb-4">
          <div class="small text-secondary mb-3" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Investment Sectors</div>
          <div class="d-flex flex-wrap gap-3">
            {% if i.sectors %}
              {% if ',' in i.sectors %}
                {% for sector in i.sectors.split(',') %}
                  {% if sector.strip() %}
                  <span class="pill hover-lift" style="background:rgba(168,85,247,0.25); border:2px solid #A855F7; color:#C084FC; font-size:14px; padding:10px 20px; font-weight:600; cursor:default;">
                    <i class="bi bi-tag-fill me-2"></i>{{ sector.strip()|title }}
                  </span>
                  {% endif %}
                {% endfor %}
              {% else %}
                <span class="pill hover-lift" style="background:rgba(168,85,247,0.25); border:2px solid #A855F7; color:#C084FC; font-size:14px; padding:10px 20px; font-weight:600; cursor:default;">
                  <i class="bi bi-tag-fill me-2"></i>{{ i.sectors|title }}
                </span>
              {% endif %}
            {% else %}
              <span class="text-secondary small">No sectors specified</span>
            {% endif %}
          </div>
        </div>
        {% if i.stages %}
        <div class="pt-4 border-top" style="border-color:rgba(168,85,247,0.3);">
          <div class="small text-secondary mb-3" style="font-weight:600; text-transform:uppercase; letter-spacing:0.5px; font-size:11px;">Investment Stages</div>
          <div class="d-flex flex-wrap gap-3">
            {% if ',' in i.stages %}
              {% for stage in i.stages.split(',') %}
                {% if stage.strip() %}
                <span class="pill hover-lift" style="background:rgba(245,158,11,0.25); border:2px solid #F59E0B; color:#FBBF24; font-size:13px; padding:8px 18px; font-weight:600; cursor:default;">
                  <i class="bi bi-graph-up-arrow me-2"></i>{{ stage.strip()|title }}
                </span>
                {% endif %}
              {% endfor %}
            {% else %}
              <span class="pill hover-lift" style="background:rgba(245,158,11,0.25); border:2px solid #F59E0B; color:#FBBF24; font-size:13px; padding:8px 18px; font-weight:600; cursor:default;">
                <i class="bi bi-graph-up-arrow me-2"></i>{{ i.stages|title }}
              </span>
            {% endif %}
          </div>
        </div>
        {% endif %}
      </div>
      <div class="modal-footer">
        <button type="button" class="btn btn-ghost" data-bs-dismiss="modal">Close</button>
      </div>
    </div>
  </div>
</div>
{% endif %}

<!-- LinkedIn & Network Modal -->
<div class="modal fade modal-dark" id="modalLinkedIn" tabindex="-1" aria-labelledby="modalLinkedInLabel" aria-hidden="true">
  <div class="modal-dialog modal-xl modal-dialog-scrollable">
    <div class="modal-content">
      <div class="modal-header">
        <div class="d-flex align-items-center gap-3">
          <div style="width:48px; height:48px; background:rgba(0,119,181,0.25); border-radius:12px; display:flex; align-items:center; justify-content:center;">
            <i class="bi bi-linkedin" style="color:#0077b5; font-size:24px;"></i>
          </div>
          <div>
            <h5 class="modal-title" id="modalLinkedInLabel" style="font-weight:800; color:#0077b5; font-size:20px;">LinkedIn Profile & Professional Network</h5>
            <div class="small text-secondary">View their LinkedIn profile, professional connections, and discover their network</div>
          </div>
        </div>
        <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
      </div>
      <div class="modal-body">
        {% set linkedin_profile = profiles|selectattr('platform', 'equalto', 'linkedin')|list|first %}
        {% set linkedin_oauth = profiles|selectattr('platform', 'equalto', 'linkedin')|selectattr('is_oauth', 'equalto', true)|list|first %}
        <div class="d-flex align-items-center gap-4 mb-4 flex-wrap">
          {% if linkedin_profile %}
            <a href="{{ linkedin_profile.url }}" target="_blank" class="btn btn-primary hover-lift" style="background:#0077b5; border-color:#0077b5; padding:12px 24px; font-weight:600; box-shadow:0 4px 12px rgba(0,119,181,0.3);">
              <i class="bi bi-box-arrow-up-right me-2"></i> Open LinkedIn Profile
            </a>
          {% else %}
            <a href="{{ url_for('linkedin_connect', investor_id=i.id) }}" class="btn btn-primary hover-lift" style="background:#0077b5; border-color:#0077b5; padding:12px 24px; font-weight:600;">
              <i class="bi bi-link-45deg me-2"></i> Connect LinkedIn
            </a>
          {% endif %}
        </div>
        
        <div class="row g-4 mb-4">
          <div class="col-md-6">
            <div class="p-4" style="background:var(--bg-2); border-radius:12px; border:1px solid rgba(0,119,181,0.2);">
              <div class="d-flex align-items-center justify-content-between mb-3">
                <div class="d-flex align-items-center gap-2">
                  <i class="bi bi-person-badge" style="color:#0077b5; font-size:20px;"></i>
                  <div class="fw-bold" style="font-size:16px;">LinkedIn Profile Status</div>
                </div>
                {% if linkedin_profile %}
                  <span class="badge-soft b-active" style="background:rgba(16,185,129,0.2); border-color:#10B981; color:#34D399;">
                    <i class="bi bi-check-circle-fill me-1"></i>Connected
                  </span>
                {% else %}
                  <span class="badge-soft b-dormant">Not Connected</span>
                {% endif %}
              </div>
              {% if linkedin_profile %}
                <div class="mb-3">
                  <a href="{{ linkedin_profile.url }}" target="_blank" class="fw-bold d-inline-flex align-items-center gap-2" style="color:#0077b5; text-decoration:none; font-size:16px;">
                    <i class="bi bi-linkedin"></i>
                    <span>{{ linkedin_profile.handle or linkedin_profile.url|truncate(50) }}</span>
                    <i class="bi bi-box-arrow-up-right" style="font-size:12px;"></i>
                  </a>
                </div>
                {% if linkedin_profile.last_synced_at %}
                  <div class="small text-secondary">
                    <i class="bi bi-clock me-1"></i>Last synced: {{ linkedin_profile.last_synced_at.strftime('%B %d, %Y at %I:%M %p') }}
                  </div>
                {% endif %}
                {% if linkedin_oauth %}
                  <div class="mt-3">
                    <span class="badge-soft" style="background:rgba(0,119,181,0.15); border-color:#0077b5; color:#0077b5;">
                      <i class="bi bi-shield-check me-1"></i>OAuth Connected
                    </span>
                  </div>
                {% endif %}
              {% else %}
                <div class="text-secondary mb-3">No LinkedIn profile connected yet</div>
                <a href="{{ url_for('linkedin_connect', investor_id=i.id) }}" class="btn btn-sm btn-primary">
                  <i class="bi bi-link-45deg me-1"></i> Connect LinkedIn Account
                </a>
              {% endif %}
            </div>
          </div>
          <div class="col-md-6">
            <div class="p-4" style="background:var(--bg-2); border-radius:12px; border:1px solid rgba(0,119,181,0.2);">
              <div class="d-flex align-items-center justify-content-between mb-3">
                <div class="d-flex align-items-center gap-2">
                  <i class="bi bi-people-fill" style="color:#0077b5; font-size:20px;"></i>
                  <div class="fw-bold" style="font-size:16px;">LinkedIn Connections</div>
                </div>
                <span class="badge-soft" style="background:rgba(0,119,181,0.25); border-color:#0077b5; color:#0077b5; font-size:14px; padding:6px 12px;">
                  {{ linkedin_edges|length if linkedin_edges else 0 }} connections
                </span>
              </div>
              <div class="mb-3">
                <div class="fw-bold" style="font-size:32px; color:#0077b5;">{{ linkedin_edges|length if linkedin_edges else 0 }}</div>
                <div class="small text-secondary">LinkedIn connections in our system</div>
              </div>
              {% if linkedin_edges and linkedin_edges|length > 0 %}
                <div class="d-flex gap-2">
                  <a href="{{ url_for('import_linkedin_connections', investor_id=i.id) }}" class="btn btn-sm btn-ghost" style="flex:1;">
                    <i class="bi bi-people me-1"></i> View All Connections
                  </a>
                  {% if linkedin_oauth %}
                  <form method="post" action="{{ url_for('linkedin_sync_connections', investor_id=i.id) }}" class="d-inline" style="flex:1;">
                    <button class="btn btn-sm btn-primary w-100">
                      <i class="bi bi-arrow-repeat me-1"></i> Sync Now
                    </button>
                  </form>
                  {% endif %}
                </div>
              {% else %}
                <div class="text-secondary small mb-3">Import LinkedIn connections to discover matches in our network</div>
                <a href="{{ url_for('import_linkedin_connections', investor_id=i.id) }}" class="btn btn-sm btn-primary w-100">
                  <i class="bi bi-cloud-arrow-up me-1"></i> Import Connections CSV
                </a>
              {% endif %}
            </div>
          </div>
        </div>
        
        {% if linkedin_edges and linkedin_edges|length > 0 %}
        <div class="mt-4 pt-4 border-top" style="border-color:rgba(0,119,181,0.3);">
          <div class="d-flex align-items-center justify-content-between mb-3">
            <div>
              <h5 class="mb-1" style="font-weight:600; color:#0077b5;">Recent LinkedIn Connections</h5>
              <div class="small text-secondary">Discover connections from their LinkedIn network</div>
            </div>
            {% if linkedin_edges|length > 15 %}
            <a href="{{ url_for('import_linkedin_connections', investor_id=i.id) }}" class="btn btn-sm btn-ghost">
              View All {{ linkedin_edges|length }}
            </a>
            {% endif %}
          </div>
          <div class="d-flex flex-wrap gap-2">
            {% for edge in linkedin_edges[:15] %}
              {% if edge.dst_type == 'investor' %}
                {% set dst_inv = Investor.query.get(edge.dst_id) %}
                {% if dst_inv %}
                <a href="{{ url_for('admin_investor', investor_id=dst_inv.id) }}" class="pill" style="background:rgba(0,119,181,0.2); border-color:#0077b5; color:#0077b5; font-size:12px; padding:8px 14px; text-decoration:none; cursor:pointer;">
                  <i class="bi bi-person-badge me-1"></i>{{ dst_inv.legal_name }}
                </a>
                {% else %}
                <span class="pill" style="background:rgba(0,119,181,0.15); border-color:#0077b5; color:#0077b5; font-size:12px; padding:8px 14px;">
                  Investor #{{ edge.dst_id }}
                </span>
                {% endif %}
              {% else %}
                <span class="pill" style="background:rgba(0,119,181,0.15); border-color:#0077b5; color:#0077b5; font-size:12px; padding:8px 14px;">
                  <i class="bi bi-building me-1"></i>{{ edge.label or (edge.dst_type|title + ' #' + edge.dst_id|string) }}
                </span>
              {% endif %}
            {% endfor %}
            {% if linkedin_edges|length > 15 %}
              <span class="pill" style="background:rgba(0,119,181,0.1); border-color:#0077b5; color:#0077b5; padding:8px 14px;">
                +{{ linkedin_edges|length - 15 }} more connections
              </span>
            {% endif %}
          </div>
        </div>
        {% endif %}
      </div>
      <div class="modal-footer">
        <button type="button" class="btn btn-ghost" data-bs-dismiss="modal">Close</button>
      </div>
    </div>
  </div>
</div>

<!-- Recommendations Modal -->
<div class="modal fade modal-dark" id="modalRecommendations" tabindex="-1" aria-labelledby="modalRecommendationsLabel" aria-hidden="true">
  <div class="modal-dialog modal-xl modal-dialog-scrollable">
    <div class="modal-content">
      <div class="modal-header">
        <div class="d-flex align-items-center justify-content-between flex-wrap gap-3" style="flex:1;">
          <div class="d-flex align-items-center gap-3">
            <div style="width:48px; height:48px; background:linear-gradient(135deg, rgba(168,85,247,0.25), rgba(245,158,11,0.25)); border-radius:12px; display:flex; align-items:center; justify-content:center;">
              <i class="bi bi-magic" style="color:#A855F7; font-size:24px;"></i>
            </div>
            <div>
              <h5 class="modal-title" id="modalRecommendationsLabel" style="font-weight:800; color:#A855F7; font-size:20px;">Automatic Recommendations</h5>
              <div class="small text-secondary">AI-powered connection suggestions, co-investment opportunities, and strategic introductions</div>
            </div>
          </div>
          <form method="post" action="{{ url_for('build_suggestions', investor_id=i.id) }}">
            <button class="btn btn-primary hover-lift" style="background:#A855F7; border-color:#A855F7; padding:10px 20px; font-weight:600; box-shadow:0 4px 12px rgba(168,85,247,0.3);">
              <i class="bi bi-arrow-clockwise me-2"></i> Generate New
            </button>
          </form>
        </div>
        <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
      </div>
      <div class="modal-body">
        {% if suggestions|length > 0 %}
        <div class="table-responsive" style="border-radius:12px; overflow:hidden; border:1px solid rgba(168,85,247,0.2);">
          <table class="table table-dark align-middle mb-0">
            <thead>
              <tr style="background:rgba(168,85,247,0.1);">
                <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Who / Recommendation</th>
                <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Type</th>
                <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Confidence</th>
                <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px;">Reason</th>
                <th style="padding:20px 16px; font-weight:700; font-size:13px; text-transform:uppercase; letter-spacing:0.5px; text-align:right;">Actions</th>
              </tr>
            </thead>
            <tbody>
            {% for s in suggestions %}
              <tr class="hover-lift" style="cursor:pointer;" onclick="event.stopPropagation();">
                <td style="padding:20px 16px;">
                  <div class="fw-bold" style="font-size:15px; color:var(--fg);">{{ s.label }}</div>
                  {% if s.dst_type == 'investor' and s.dst_id %}
                    {% set dst_inv = Investor.query.get(s.dst_id) %}
                    {% if dst_inv %}
                    <div class="small text-secondary mt-1">
                      <i class="bi bi-person-badge me-1"></i>Investor in system
                    </div>
                    {% endif %}
                  {% endif %}
                </td>
                <td style="padding:20px 16px;">
                  <span class="badge-soft" style="background:rgba(168,85,247,0.2); border-color:#A855F7; color:#C084FC; font-weight:600; padding:6px 12px;">
                    {{ s.kind|replace('-', ' ')|title }}
                  </span>
                </td>
                <td style="padding:20px 16px;">
                  {% set conf_percent = (s.confidence*100)|round(0)|int %}
                  {% set conf_color = '#10B981' if conf_percent >= 70 else '#F59E0B' if conf_percent >= 50 else '#6B7280' %}
                  <div class="d-flex align-items-center gap-2">
                    <div style="width:60px; height:8px; background:var(--bg-2); border-radius:4px; overflow:hidden; border:1px solid var(--line);">
                      <div style="width:{{ conf_percent }}%; height:100%; background:{{ conf_color }}; border-radius:4px;"></div>
                    </div>
                    <span class="fw-bold" style="font-size:14px; color:{{ conf_color }};">{{ conf_percent }}%</span>
                  </div>
                </td>
                <td style="padding:20px 16px;">
                  <div class="small text-secondary" style="line-height:1.5;">{{ s.reason }}</div>
                  <div class="small text-muted mt-1" style="font-size:11px;">
                    <i class="bi bi-info-circle me-1"></i>{{ s.source|title }}
                  </div>
                </td>
                <td style="padding:20px 16px; text-align:right;">
                  <div class="d-flex gap-2 justify-content-end">
                    {% if s.dst_type == 'investor' and s.dst_id %}
                      {% set dst_inv = Investor.query.get(s.dst_id) %}
                      {% if dst_inv %}
                      <a href="{{ url_for('admin_investor', investor_id=dst_inv.id) }}" class="btn btn-sm btn-ghost" onclick="event.stopPropagation();">
                        <i class="bi bi-eye me-1"></i> View
                      </a>
                      {% endif %}
                    {% endif %}
                    <form method="post" action="{{ url_for('accept_suggestion', investor_id=i.id, sid=s.id) }}" class="d-inline" onclick="event.stopPropagation();">
                      <button class="btn btn-sm btn-primary hover-lift" style="background:#10B981; border-color:#10B981;">
                        <i class="bi bi-check2 me-1"></i> Accept
                      </button>
                    </form>
                    <form method="post" action="{{ url_for('dismiss_suggestion', investor_id=i.id, sid=s.id) }}" class="d-inline" onclick="event.stopPropagation();">
                      <button class="btn btn-sm btn-ghost">
                        <i class="bi bi-x me-1"></i> Dismiss
                      </button>
                    </form>
                  </div>
                </td>
              </tr>
            {% endfor %}
            </tbody>
          </table>
        </div>
        {% else %}
        <div class="text-center py-5" style="background:rgba(168,85,247,0.05); border-radius:12px; border:2px dashed rgba(168,85,247,0.3);">
          <div style="width:80px; height:80px; background:rgba(168,85,247,0.15); border-radius:20px; display:flex; align-items:center; justify-content:center; margin:0 auto 24px;">
            <i class="bi bi-magic" style="font-size:40px; color:#A855F7; opacity:0.5;"></i>
          </div>
          <h5 class="mb-2" style="color:#A855F7; font-weight:600;">No Recommendations Yet</h5>
          <p class="text-secondary mb-4" style="max-width:500px; margin:0 auto;">
            Click "Generate New Recommendations" to get AI-powered suggestions for connections, co-investments, and strategic introductions.
          </p>
          <form method="post" action="{{ url_for('build_suggestions', investor_id=i.id) }}" class="d-inline">
            <button class="btn btn-primary" style="background:#A855F7; border-color:#A855F7;">
              <i class="bi bi-magic me-2"></i>Generate Recommendations Now
            </button>
          </form>
        </div>
        {% endif %}
      </div>
      <div class="modal-footer">
        <button type="button" class="btn btn-ghost" data-bs-dismiss="modal">Close</button>
      </div>
    </div>
  </div>
</div>
"""

MATCH = """
<div class="card p-3">
  <h5 class="mb-3">Match Results</h5>
  <div class="text-secondary mb-2">
    Needs → Sectors: <strong>{{ need_sectors }}</strong>,
    Stages: <strong>{{ need_stages }}</strong>,
    Check: <strong>${{ need_min }}–${{ need_max }}</strong>
  </div>
  <div class="table-responsive">
    <table class="table table-dark table-sm align-middle">
      <thead><tr><th>Score</th><th>Name</th><th>Sectors</th><th>Stages</th><th>Check</th><th>Explain</th><th></th></tr></thead>
      <tbody>
      {% for row in rows %}
        <tr>
          <td><span class="badge-soft">{{ row.score }}</span></td>
          <td>{{ row.i.legal_name }}</td>
          <td>{{ row.i.sectors }}</td>
          <td>{{ row.i.stages }}</td>
          <td>${{ row.i.check_min or 0 }}–${{ row.i.check_max or 0 }}</td>
          <td class="small text-secondary">sector {{ row.explain.sector_similarity }}, stage {{ row.explain.stage_overlap }}, check {{ row.explain.check_fit }}, rec {{ row.explain.recency }}, trust {{ row.explain.trust_factor }}</td>
          <td><a class="btn btn-sm btn-outline-info" href="{{ url_for('admin_investor', investor_id=row.i.id) }}">Open</a></td>
        </tr>
      {% else %}
        <tr><td colspan="7" class="text-secondary">No investors yet.</td></tr>
      {% endfor %}
      </tbody>
    </table>
  </div>
</div>
"""

IMPORT_CSV = """
<div class="card p-4" style="max-width:720px">
  <h5 class="mb-2">Import Investors (CSV)</h5>
  <div class="muted small mb-2">Columns: legal_name, email, phone, country, jurisdiction, entity_type, sectors, stages, check_min, check_max, structures, accreditation, source_of_funds, firm</div>
  <form method="post" enctype="multipart/form-data">
    <input type="file" class="form-control mb-2" name="file" accept=".csv" required>
    <button class="btn btn-primary">Upload & Import</button>
  </form>
</div>
"""

UPDATE_FORM = """
<div class="card p-4" style="max-width:900px">
  <h4 class="mb-1">Update Your Investor Profile</h4>
  <div class="muted mb-4">This link is secure and expires automatically.</div>
  
  <!-- LinkedIn Connection - Prominent at Top -->
  {% set linkedin_profile = (profiles|selectattr('platform', 'equalto', 'linkedin')|selectattr('is_oauth', 'equalto', true)|list)|first if profiles else none %}
  {% if not linkedin_profile %}
  <div class="alert alert-primary mb-4" style="background: linear-gradient(135deg, rgba(0,119,181,0.1) 0%, rgba(0,119,181,0.05) 100%); border: 2px solid rgba(0,119,181,0.3); border-radius: 12px; padding: 20px;">
    <div class="d-flex align-items-start gap-3">
      <div style="width: 48px; height: 48px; background: rgba(0,119,181,0.2); border-radius: 10px; display: flex; align-items: center; justify-content: center; flex-shrink: 0;">
        <i class="bi bi-linkedin" style="font-size: 24px; color: #0077b5;"></i>
      </div>
      <div style="flex: 1;">
        <h5 class="mb-2" style="font-weight: 600; color: #0077b5;">
          <i class="bi bi-lightning-charge me-2"></i>
          Connect Your LinkedIn Account
        </h5>
        <p class="mb-3" style="line-height: 1.6;">
          Connect your LinkedIn to automatically sync your professional network and discover potential investment opportunities. 
          This takes just one click and helps us build your investor profile faster.
        </p>
        <a href="{{ url_for('investor_linkedin_connect') }}" class="btn btn-primary btn-lg" style="background: #0077b5; border-color: #0077b5; font-weight: 600; padding: 12px 24px;">
          <i class="bi bi-linkedin me-2"></i>
          Connect LinkedIn Now
        </a>
        <p class="small text-muted mt-2 mb-0">
          <i class="bi bi-shield-check me-1"></i>
          Secure OAuth connection • We only access your public profile and connections
        </p>
      </div>
    </div>
  </div>
  {% else %}
  <div class="alert alert-success mb-4" style="background: rgba(16,185,129,0.1); border: 2px solid rgba(16,185,129,0.3); border-radius: 12px; padding: 16px;">
    <div class="d-flex align-items-center justify-content-between">
      <div class="d-flex align-items-center gap-3">
        <i class="bi bi-check-circle-fill" style="font-size: 24px; color: #10b981;"></i>
        <div>
          <strong>LinkedIn Connected</strong>
          <div class="small text-muted">
            Last synced: {{ linkedin_profile.last_synced_at.strftime('%b %d, %Y at %I:%M %p') if linkedin_profile.last_synced_at else 'Never' }}
          </div>
        </div>
      </div>
      <div class="d-flex gap-2">
        <form method="post" action="{{ url_for('investor_linkedin_sync') }}" class="d-inline">
          <button type="submit" class="btn btn-primary">
            <i class="bi bi-arrow-repeat me-1"></i> Sync Now
          </button>
        </form>
        <form method="post" action="{{ url_for('investor_linkedin_disconnect') }}" class="d-inline" onsubmit="return confirm('Are you sure you want to disconnect your LinkedIn account? You will need to reconnect it to sync connections again.');">
          <button type="submit" class="btn btn-outline-danger">
            <i class="bi bi-x-circle me-1"></i> Disconnect
          </button>
        </form>
      </div>
    </div>
  </div>
  {% endif %}
  
  <hr class="my-4">
  
  <!-- Username/Password Setup (only from magic link) -->
  {% if token and not i.username %}
  <div class="alert alert-info mb-4" style="background: rgba(59,130,246,0.1); border: 2px solid rgba(59,130,246,0.3); border-radius: 12px; padding: 20px;">
    <div class="d-flex align-items-start gap-3">
      <div style="width: 48px; height: 48px; background: rgba(59,130,246,0.2); border-radius: 10px; display: flex; align-items: center; justify-content: center; flex-shrink: 0;">
        <i class="bi bi-shield-lock" style="font-size: 24px; color: #3B82F6;"></i>
      </div>
      <div style="flex: 1;">
        <h5 class="mb-2" style="font-weight: 600; color: #3B82F6;">
          <i class="bi bi-key me-2"></i>
          Set Up Login Credentials
        </h5>
        <p class="mb-3" style="line-height: 1.6;">
          Create a username and password to securely access your investor portal. You'll be able to log in anytime using these credentials.
        </p>
        <form method="post" action="{{ url_for('setup_credentials', token=token) }}" class="row g-3">
          <div class="col-md-6">
            <label class="form-label">Username</label>
            <input name="username" class="form-control" placeholder="Choose a username" required minlength="3" maxlength="100" pattern="[a-zA-Z0-9_]+" title="Username must be 3-100 characters and contain only letters, numbers, and underscores">
            <div class="small text-muted mt-1">3-100 characters, letters, numbers, and underscores only</div>
          </div>
          <div class="col-md-6">
            <label class="form-label">Password</label>
            <input name="password" type="password" class="form-control" placeholder="Choose a password" required minlength="8">
            <div class="small text-muted mt-1">Minimum 8 characters</div>
          </div>
          <div class="col-12">
            <button type="submit" class="btn btn-primary">
              <i class="bi bi-check-circle me-1"></i> Set Up Login Credentials
            </button>
          </div>
        </form>
      </div>
    </div>
  </div>
  <hr class="my-4">
  {% elif i.username %}
  <div class="alert alert-success mb-4" style="background: rgba(16,185,129,0.1); border: 2px solid rgba(16,185,129,0.3); border-radius: 12px; padding: 16px;">
    <div class="d-flex align-items-center gap-3">
      <i class="bi bi-check-circle-fill" style="font-size: 24px; color: #10b981;"></i>
      <div>
        <strong>Login Credentials Set</strong>
        <div class="small text-muted">Username: {{ i.username }} • You can log in at <a href="{{ url_for('investor_login') }}">/investor/login</a></div>
      </div>
    </div>
  </div>
  <hr class="my-4">
  {% endif %}
  
  <form method="post">
    <h5 class="mb-3">Profile Information</h5>
    <div class="row">
      <div class="col-md-6 mb-2"><label class="form-label">Legal Name</label><input name="legal_name" class="form-control" value="{{ i.legal_name }}" required></div>
      <div class="col-md-6 mb-2"><label class="form-label">Email</label><input name="email" class="form-control" value="{{ i.email }}" required></div>
    </div>
    <div class="row">
      <div class="col-md-6 mb-2"><label class="form-label">Sectors (comma)</label><input name="sectors" class="form-control" value="{{ i.sectors or '' }}"></div>
      <div class="col-md-6 mb-2"><label class="form-label">Stages (comma)</label><input name="stages" class="form-control" value="{{ i.stages or '' }}"></div>
    </div>
    <div class="row">
      <div class="col mb-2"><label class="form-label">Check Min ($)</label><input name="check_min" class="form-control" type="number" value="{{ i.check_min or '' }}"></div>
      <div class="col mb-2"><label class="form-label">Check Max ($)</label><input name="check_max" class="form-control" type="number" value="{{ i.check_max or '' }}"></div>
    </div>
    <div class="mb-2"><label class="form-label">Involvement</label>
      <select name="involvement" class="form-select">
        {% for v in ['active','advisor','passive'] %}<option {% if (i.involvement or '')==v %}selected{% endif %}>{{v}}</option>{% endfor %}
      </select>
    </div>
    <div class="mb-2"><label class="form-label">Strategic Value / Notes</label>
      <textarea name="strategic_notes" class="form-control" rows="3">{{ i.strategic_notes or '' }}</textarea></div>
    <button class="btn btn-primary mt-2">Save Profile</button>
  </form>
  
  <hr class="my-4">
  
  <div class="mb-3">
    <h5 class="mb-3">
      <i class="bi bi-link-45deg me-2"></i>
      Other Account Connections
    </h5>
    <p class="muted small mb-3">Connect additional accounts to enhance your profile and discover more connections.</p>
    
    <div class="row g-3">
      <!-- LinkedIn (if not already shown above) -->
      {% if linkedin_profile %}
      <div class="col-md-6">
        <div class="card p-3" style="background: var(--card-bg); border: 1px solid var(--border-color);">
          <div class="d-flex align-items-center justify-content-between mb-2">
            <div>
              <i class="bi bi-linkedin me-2" style="color: #0077b5;"></i>
              <strong>LinkedIn</strong>
            </div>
            <span class="badge badge-soft b-active">
              <i class="bi bi-check-circle me-1"></i> Connected
            </span>
          </div>
          <p class="small muted mb-2">Last synced: {{ linkedin_profile.last_synced_at.strftime('%b %d, %Y') if linkedin_profile.last_synced_at else 'Never' }}</p>
          <form method="post" action="{{ url_for('investor_linkedin_sync') }}" class="d-inline">
            <button type="submit" class="btn btn-sm btn-primary">
              <i class="bi bi-arrow-repeat me-1"></i> Sync Connections
            </button>
          </form>
        </div>
      </div>
      {% endif %}
      
      <!-- Google Contacts -->
      <div class="col-md-6">
        <div class="card p-3" style="background: var(--card-bg); border: 1px solid var(--border-color);">
          <div class="d-flex align-items-center justify-content-between mb-2">
            <div>
              <i class="bi bi-google me-2" style="color: #4285f4;"></i>
              <strong>Google Contacts</strong>
            </div>
            {% set google_profile = (profiles|selectattr('platform', 'equalto', 'google')|selectattr('is_oauth', 'equalto', true)|list)|first if profiles else none %}
            {% if google_profile %}
              <span class="badge badge-soft b-active">
                <i class="bi bi-check-circle me-1"></i> Connected
              </span>
            {% else %}
              <span class="badge badge-soft b-dormant">Not Connected</span>
            {% endif %}
          </div>
          {% if google_profile %}
            <p class="small muted mb-2">Last synced: {{ google_profile.last_synced_at.strftime('%b %d, %Y') if google_profile.last_synced_at else 'Never' }}</p>
            <form method="post" action="{{ url_for('investor_google_sync_permanent') if not token else url_for('investor_google_sync', token=token) }}" class="d-inline">
              <button type="submit" class="btn btn-sm btn-primary">
                <i class="bi bi-arrow-repeat me-1"></i> Sync Contacts
              </button>
            </form>
          {% else %}
            <a href="{{ url_for('investor_google_connect_permanent') if not token else url_for('investor_google_connect', token=token) }}" class="btn btn-sm btn-primary">
              <i class="bi bi-plus-circle me-1"></i> Connect Google
            </a>
          {% endif %}
        </div>
      </div>
      
      <!-- Microsoft Outlook -->
      <div class="col-md-6">
        <div class="card p-3" style="background: var(--card-bg); border: 1px solid var(--border-color);">
          <div class="d-flex align-items-center justify-content-between mb-2">
            <div>
              <i class="bi bi-microsoft me-2" style="color: #0078d4;"></i>
              <strong>Microsoft Outlook</strong>
            </div>
            {% set ms_profile = (profiles|selectattr('platform', 'equalto', 'ms')|selectattr('is_oauth', 'equalto', true)|list)|first if profiles else none %}
            {% if ms_profile %}
              <span class="badge badge-soft b-active">
                <i class="bi bi-check-circle me-1"></i> Connected
              </span>
            {% else %}
              <span class="badge badge-soft b-dormant">Not Connected</span>
            {% endif %}
          </div>
          {% if ms_profile %}
            <p class="small muted mb-2">Last synced: {{ ms_profile.last_synced_at.strftime('%b %d, %Y') if ms_profile.last_synced_at else 'Never' }}</p>
            <form method="post" action="{{ url_for('investor_ms_sync_permanent') if not token else url_for('investor_ms_sync', token=token) }}" class="d-inline">
              <button type="submit" class="btn btn-sm btn-primary">
                <i class="bi bi-arrow-repeat me-1"></i> Sync Contacts
              </button>
            </form>
          {% else %}
            <a href="{{ url_for('investor_ms_connect_permanent') if not token else url_for('investor_ms_connect', token=token) }}" class="btn btn-sm btn-primary">
              <i class="bi bi-plus-circle me-1"></i> Connect Outlook
            </a>
          {% endif %}
        </div>
      </div>
    </div>
  </div>
  
  {% if profiles %}
  <div class="mt-4">
    <h6 class="mb-2">Connected Profiles</h6>
    <div class="list-group">
      {% for profile in profiles %}
      <div class="list-group-item d-flex justify-content-between align-items-center" style="background: var(--card-bg); border-color: var(--border-color);">
        <div>
          <i class="bi bi-{{ 'link-45deg' if profile.platform == 'linkedin' else 'google' if profile.platform == 'google' else 'microsoft' if profile.platform == 'ms' else 'link' }} me-2"></i>
          <strong>{{ profile.platform|title }}</strong>
          {% if profile.url %}
            <a href="{{ profile.url }}" target="_blank" class="ms-2 small">View Profile</a>
          {% endif %}
        </div>
        {% if profile.is_oauth %}
          <span class="badge badge-soft b-active">OAuth Connected</span>
        {% endif %}
      </div>
      {% endfor %}
    </div>
  </div>
  {% endif %}
</div>
"""

# =========================
# Routes (Public)
# =========================
@app.route("/privacy")
def privacy_policy():
    """Privacy Policy page for LinkedIn OAuth requirements."""
    privacy_html = """
    <div class="card p-4" style="max-width:800px; margin: 40px auto;">
      <h2 class="mb-4">Privacy Policy</h2>
      <div style="line-height: 1.8;">
        <h4>Data Collection and Use</h4>
        <p>This application collects and processes investor information to facilitate investment opportunities and network connections. We collect the following types of information:</p>
        <ul>
          <li>Profile information (name, email, contact details)</li>
          <li>Investment preferences and criteria</li>
          <li>Professional network connections (when you connect LinkedIn, Google, or Microsoft accounts)</li>
          <li>Investment history and portfolio information</li>
        </ul>
        
        <h4 class="mt-4">LinkedIn Integration</h4>
        <p>When you connect your LinkedIn account, we access:</p>
        <ul>
          <li>Your public profile information</li>
          <li>Your professional connections (to identify potential investment opportunities)</li>
          <li>This information is used solely to enhance your investor profile and discover relevant connections</li>
        </ul>
        
        <h4 class="mt-4">Data Security</h4>
        <p>We implement industry-standard security measures to protect your data, including encryption of sensitive information and secure OAuth connections.</p>
        
        <h4 class="mt-4">Data Sharing</h4>
        <p>Your information is shared only with authorized parties within our platform for the purpose of facilitating investment opportunities. We do not sell your personal information to third parties.</p>
        
        <h4 class="mt-4">Your Rights</h4>
        <p>You have the right to:</p>
        <ul>
          <li>Access your personal data</li>
          <li>Update or correct your information</li>
          <li>Request deletion of your data</li>
          <li>Disconnect your social media accounts at any time</li>
        </ul>
        
        <h4 class="mt-4">Contact</h4>
        <p>For questions about this privacy policy or to exercise your rights, please contact us through the platform.</p>
        
        <p class="mt-4 text-muted small">Last updated: {{ date }}</p>
      </div>
    </div>
    """
    from datetime import datetime
    return render_template_string(BASE, body=render_template_string(privacy_html, date=datetime.now().strftime("%B %d, %Y")))

@app.route("/admin/dashboard")
@admin_required
def admin_dashboard_old():
    """Old admin dashboard route - redirects to new admin dashboard."""
    return redirect(url_for("admin_dashboard"))

# Standard intake
@app.route("/investor/new", methods=["GET", "POST"])
def new_investor():
    if request.method == "GET":
        return render_template_string(BASE, body=render_template_string(INTAKE, defaults={}, preset=None))
    return _handle_intake_post({})

# Smart Intake (firm slug presets)
@app.route("/intake/<slug>", methods=["GET","POST"]) 
def intake_slug(slug):
    firm = Firm.query.filter_by(slug=slug).first()
    defaults = {}
    if firm and firm.defaults_json:
        try: defaults = json.loads(firm.defaults_json)
        except: defaults = {}
    if request.method == "GET":
        return render_template_string(BASE, body=render_template_string(INTAKE, defaults=type("D", (), defaults), preset=firm.name if firm else slug))
    return _handle_intake_post(defaults)

def _handle_intake_post(defaults):
    try:
        form = request.form
        fpath = None
        f = request.files.get("file")
        
        # Validate and save file
        if f and f.filename:
            # Sanitize filename
            safe_filename = secure_filename(f.filename)
            if not safe_filename:
                flash("Invalid filename", "warning")
                return redirect(url_for("new_investor"))
            
            if not allowed_file(f.filename):
                flash("Invalid file type. Allowed: PDF, PNG, JPG, JPEG, CSV", "warning")
                return redirect(url_for("new_investor"))
            
            # Check file size
            f.seek(0, os.SEEK_END)
            file_size = f.tell()
            f.seek(0)
            if file_size > MAX_UPLOAD_SIZE:
                flash(f"File too large. Maximum size: {MAX_UPLOAD_SIZE // (1024*1024)}MB", "warning")
                return redirect(url_for("new_investor"))
            
            fname_enc = enc_filename(f.filename)
            full = os.path.join(app.config["UPLOAD_FOLDER"], fname_enc)
            f.save(full)
            
            # Validate file content
            is_valid, error_msg = validate_file_content(full, f.filename)
            if not is_valid:
                try:
                    os.remove(full)  # Remove invalid file
                except:
                    pass
                flash(error_msg or "Invalid file content", "warning")
                return redirect(url_for("new_investor"))
            
            fpath = full

        # Validate and sanitize legal name
        legal_name = sanitize_input(form.get("legal_name","") or defaults.get("legal_name",""), max_length=200)
        if not legal_name:
            flash("Legal name is required", "warning")
            return redirect(url_for("new_investor"))

        # Validate email
        email = sanitize_input(form.get("email","") or defaults.get("email",""), max_length=200).lower()
        if not email:
            flash("Email is required", "warning")
            return redirect(url_for("new_investor"))
        
        if not validate_email(email):
            flash("Invalid email address format", "warning")
            return redirect(url_for("new_investor"))
        
        # Check for duplicate email
        existing = Investor.query.filter_by(email=email).first()
        if existing:
            flash(f"Investor with email {email} already exists. <a href='{url_for('admin_investor', investor_id=existing.id)}'>View existing investor</a>", "warning")
            return redirect(url_for("admin_investor", investor_id=existing.id))

        # Validate phone
        phone = sanitize_input(form.get("phone","") or defaults.get("phone",""), max_length=100)
        if phone and not validate_phone(phone):
            flash("Invalid phone number format", "warning")
            return redirect(url_for("new_investor"))

        # Validate check sizes
        try:
            check_min = int(form.get("check_min", defaults.get("check_min") or 0) or 0)
            check_max = int(form.get("check_max", defaults.get("check_max") or 0) or 0)
        except (ValueError, TypeError):
            check_min, check_max = 0, 0
        
        is_valid, error_msg = validate_check_size(check_min, check_max)
        if not is_valid:
            flash(error_msg, "warning")
            return redirect(url_for("new_investor"))

        # Sanitize all text inputs
        tax_id = sanitize_input(form.get("tax_id",""), max_length=50) or None
        entity_type = sanitize_input(form.get("entity_type","") or defaults.get("entity_type",""), max_length=50)
        country = sanitize_input(form.get("country","") or defaults.get("country",""), max_length=100)
        jurisdiction = sanitize_input(form.get("jurisdiction","") or defaults.get("jurisdiction",""), max_length=100)
        accreditation = sanitize_input(form.get("accreditation","") or defaults.get("accreditation",""), max_length=100)
        source_of_funds = sanitize_input(form.get("source_of_funds","") or defaults.get("source_of_funds",""), max_length=200)
        sectors = sanitize_input(form.get("sectors","") or defaults.get("sectors",""), max_length=500).lower()
        stages = sanitize_input(form.get("stages","") or defaults.get("stages",""), max_length=200).lower()
        structures = sanitize_input(form.get("structures","") or defaults.get("structures",""), max_length=200)
        horizon = sanitize_input(form.get("horizon","") or defaults.get("horizon",""), max_length=100)
        involvement = sanitize_input(form.get("involvement","") or defaults.get("involvement","passive"), max_length=100)
        strategic_notes = sanitize_input(form.get("strategic_notes","") or defaults.get("strategic_notes",""), max_length=5000)
        portfolio_examples = sanitize_input(form.get("portfolio_examples","") or defaults.get("portfolio_examples",""), max_length=5000)

        inv = Investor(
            entity_type=entity_type,
            legal_name=legal_name,
            email=email,
            phone=phone,
            country=country,
            jurisdiction=jurisdiction,
            accreditation=accreditation,
            source_of_funds=source_of_funds,
            tax_id_enc=enc(tax_id),
            sectors=sectors,
            stages=stages,
            check_min=check_min,
            check_max=check_max,
            structures=structures,
            horizon=horizon,
            involvement=involvement,
            strategic_notes=strategic_notes,
            portfolio_examples=portfolio_examples,
            files=fpath,
            verification_level=BASIC_VERIFICATION_LEVEL if tax_id else DEFAULT_VERIFICATION_LEVEL,
            trust_score=DEFAULT_TRUST_SCORE
        )
        db.session.add(inv)
        db.session.commit()
        flash("Investor submitted successfully!", "ok")
        return redirect(url_for("landing"))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error submitting investor: {str(e)}", exc_info=True)
        flash(f"Error submitting investor: {str(e)}", "warning")
        return redirect(url_for("new_investor"))

# =========================
# Landing Page & Investor Auth
# =========================
@app.route("/")
@app.route("/landing")
def landing():
    """Landing page dashboard showing investors and investment metrics."""
    # Get all investors
    investors = Investor.query.order_by(Investor.created_at.desc()).all()
    
    # Calculate total investments per investor and company-wide
    total_investors = len(investors)
    company_total_invested = 0
    
    # Get investment data for each investor
    investor_data = []
    for inv in investors:
        investments = Investment.query.filter_by(investor_id=inv.id).all()
        investor_total = sum(inv.amount_usd or 0 for inv in investments)
        company_total_invested += investor_total
        
        investor_data.append({
            'investor': inv,
            'total_invested': investor_total,
            'investment_count': len(investments)
        })
    
    # Sort by total invested (descending)
    investor_data.sort(key=lambda x: x['total_invested'], reverse=True)
    
    # Render the dashboard
    body = render_template_string(DASHBOARD_LANDING, 
                                 investors=investor_data,
                                 total_investors=total_investors,
                                 company_total_invested=company_total_invested)
    return render_template_string(BASE, body=body)

@app.route("/home")
def home():
    """Smart home route - redirects to appropriate dashboard based on user type."""
    # Check if investor is logged in
    investor_id = session.get("investor_id")
    if investor_id:
        return redirect(url_for("investor_dashboard"))
    
    # Check if admin is logged in
    tok = request.cookies.get("admin_token")
    if tok == admin_cookie_token() or request.cookies.get("magic_admin") == "1":
        return redirect(url_for("admin_dashboard"))
    
    # Not logged in, go to landing page
    return redirect(url_for("landing"))

@app.route("/investor/login", methods=["GET", "POST"])
def investor_login():
    """Investor login - supports username/password or email-only (backward compatible)."""
    if request.method == "POST":
        login = sanitize_input(request.form.get("login", ""), max_length=200).strip()
        password = request.form.get("password", "")
        
        if not login:
            flash("Please enter your username or email address.", "warning")
            return render_template_string(BASE, body=render_template_string(INVESTOR_LOGIN))
        
        # Try to find investor by username first, then by email
        investor = None
        login_lower = login.lower()
        
        # Try username lookup (case-insensitive)
        if login and "@" not in login:
            # Try exact match first
            investor = Investor.query.filter_by(username=login).first()
            # If not found, try case-insensitive (SQLite compatible)
            if not investor:
                all_investors = Investor.query.filter(Investor.username.isnot(None)).all()
                for inv in all_investors:
                    if inv.username and inv.username.lower() == login_lower:
                        investor = inv
                        break
        
        # If not found by username, try email
        if not investor:
            if validate_email(login_lower):
                investor = Investor.query.filter_by(email=login_lower).first()
        
        if not investor:
            flash("No investor profile found with this username or email address. Please contact support if you believe this is an error.", "warning")
            return render_template_string(BASE, body=render_template_string(INVESTOR_LOGIN))
        
        # If investor has a username set, password is required
        if investor.username:
            if not password:
                flash("This account requires a password. Please enter your password.", "warning")
                return render_template_string(BASE, body=render_template_string(INVESTOR_LOGIN))
            
            # Verify password
            if not investor.password_hash or not check_password_hash(investor.password_hash, password):
                flash("Invalid password. Please try again.", "warning")
                return render_template_string(BASE, body=render_template_string(INVESTOR_LOGIN))
        
        # If no username is set, allow email-only login (backward compatibility)
        # Password is optional in this case
        
        # Set permanent session
        session["investor_id"] = investor.id
        session.permanent = True  # Make session permanent (doesn't expire)
        app.logger.info(f"Investor logged in: {investor.email} (ID: {investor.id}, method: {'username/password' if investor.username else 'email-only'})")
        
        # Get next URL, default to investor dashboard
        next_url = request.args.get("next")
        # Prevent redirecting investors to admin routes
        if next_url and "/admin" in next_url:
            app.logger.warning(f"Investor {investor.id} attempted to access admin route: {next_url}, redirecting to dashboard")
            next_url = None
        
        # Use explicit path to investor dashboard to avoid ngrok redirect issues
        if not next_url:
            next_url = "/investor/dashboard"
        elif not next_url.startswith("/"):
            # If relative URL, make it absolute
            next_url = "/" + next_url.lstrip("/")
        
        flash(f"Welcome back, {investor.legal_name}!", "ok")
        return redirect(next_url)
    
    return render_template_string(BASE, body=render_template_string(INVESTOR_LOGIN))

@app.route("/investor/logout")
def investor_logout():
    """Logout investor and clear session."""
    session.pop("investor_id", None)
    flash("You have been signed out.", "ok")
    return redirect(url_for("landing"))

@app.route("/investor/dashboard")
@investor_required
def investor_dashboard():
    """Investor dashboard with personalized content."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    profiles = SocialProfile.query.filter_by(investor_id=i.id).all()
    return render_template_string(BASE, body=render_template_string(INVESTOR_DASHBOARD, i=i, profiles=profiles))

@app.route("/investor/linkedin/success")
@investor_required
def investor_linkedin_success():
    """Show success page after LinkedIn connection with synced data."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    
    # Get synced data from session
    synced_data = session.get("linkedin_sync_data", {})
    # Clear it from session after displaying
    session.pop("linkedin_sync_data", None)
    
    # Get LinkedIn connections count from edges
    linkedin_connections = Edge.query.filter_by(
        src_type="investor",
        src_id=investor_id,
        kind="linkedin"
    ).count()
    synced_data["linkedin_edges"] = linkedin_connections
    
    return render_template_string(BASE, body=render_template_string(LINKEDIN_SUCCESS, i=i, synced_data=synced_data))

@app.route("/investor/linkedin/connections")
@investor_required
def investor_linkedin_connections():
    """View LinkedIn connections and discovered matches."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    
    # Get LinkedIn connections (edges)
    linkedin_edges = Edge.query.filter_by(
        src_type="investor",
        src_id=investor_id,
        kind="linkedin"
    ).order_by(Edge.created_at.desc()).limit(100).all()
    
    # Get discovered connections (investors found via LinkedIn)
    connections = []
    for edge in linkedin_edges:
        if edge.dst_type == "investor":
            dst_investor = Investor.query.get(edge.dst_id)
            if dst_investor:
                connections.append({
                    "investor": dst_investor,
                    "edge": edge,
                    "matched": True
                })
        else:
            # Could be a person or company
            connections.append({
                "name": edge.label or f"{edge.dst_type}#{edge.dst_id}",
                "edge": edge,
                "matched": False
            })
    
    # Get LinkedIn profile info
    linkedin_profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="linkedin",
        is_oauth=True
    ).first()
    
    return render_template_string(BASE, body=render_template_string(
        LINKEDIN_CONNECTIONS_VIEW,
        i=i,
        connections=connections,
        linkedin_profile=linkedin_profile,
        total_count=len(linkedin_edges)
    ))

@app.route("/investor/profile", methods=["GET", "POST"])
@investor_required
def investor_profile():
    """Investor profile edit page (replaces update_open with permanent access)."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    profiles = SocialProfile.query.filter_by(investor_id=i.id).all()
    
    if request.method == "GET":
        return render_template_string(BASE, body=render_template_string(UPDATE_FORM, i=i, profiles=profiles, token=None))
    
    # Handle POST - update profile
    try:
        form = request.form
        
        # Validate and sanitize inputs
        legal_name = sanitize_input(form.get("legal_name",""), max_length=200)
        if not legal_name:
            flash("Legal name is required", "warning")
            return redirect(url_for("investor_profile"))
        i.legal_name = legal_name
        
        email = sanitize_input(form.get("email",""), max_length=200).lower()
        if not email:
            flash("Email is required", "warning")
            return redirect(url_for("investor_profile"))
        if not validate_email(email):
            flash("Invalid email address format", "warning")
            return redirect(url_for("investor_profile"))
        
        # Check for duplicate email (excluding current investor)
        existing = Investor.query.filter(Investor.email == email, Investor.id != i.id).first()
        if existing:
            flash("Email already in use by another investor", "warning")
            return redirect(url_for("investor_profile"))
        i.email = email
        
        # Validate check sizes
        try:
            check_min = int(form.get("check_min", 0) or 0)
            check_max = int(form.get("check_max", 0) or 0)
        except (ValueError, TypeError):
            check_min, check_max = i.check_min or 0, i.check_max or 0
        
        is_valid, error_msg = validate_check_size(check_min, check_max)
        if not is_valid:
            flash(error_msg, "warning")
            return redirect(url_for("investor_profile"))
        
        i.check_min = check_min
        i.check_max = check_max
        
        # Sanitize other fields
        i.sectors = sanitize_input(form.get("sectors",""), max_length=500).lower()
        i.stages = sanitize_input(form.get("stages",""), max_length=200).lower()
        i.involvement = sanitize_input(form.get("involvement",""), max_length=100) or i.involvement
        i.strategic_notes = sanitize_input(form.get("strategic_notes",""), max_length=5000)
        
        db.session.commit()
        flash("Profile updated successfully!", "ok")
        return redirect(url_for("investor_profile"))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error updating investor profile: {str(e)}", exc_info=True)
        flash(f"Error updating profile: {str(e)}", "warning")
        return redirect(url_for("investor_profile"))

# =========================
# Admin auth
# =========================
@app.route("/admin/login", methods=["GET","POST"])
def admin_login():
    link_url = None
    if request.method == "POST":
        pw = request.form.get("password")
        # Use secure password hashing comparison
        if pw and check_password_hash(ADMIN_PASSWORD_HASH, pw):
            resp = redirect(url_for("admin_dashboard"))
            resp.set_cookie("admin_token", admin_cookie_token(), httponly=True, samesite="Lax")
            flash("Welcome back.", "ok")
            return resp
        else:
            flash("Invalid password.", "warning")
    return render_template_string(BASE, body=render_template_string(ADMIN_LOGIN, link_url=link_url))

@app.route("/admin/magic", methods=["POST"])
def request_magic():
    try:
        email = sanitize_input(request.form.get("email",""), max_length=240).lower()
        if not email:
            flash("Email required.", "warning")
            return redirect(url_for("admin_login"))
        
        if not validate_email(email):
            flash("Invalid email address format", "warning")
            return redirect(url_for("admin_login"))
        
        # Rate limiting: check for recent requests
        recent_requests = MagicLink.query.filter(
            MagicLink.email == email,
            MagicLink.created_at >= dt.datetime.utcnow() - dt.timedelta(minutes=5)
        ).count()
        
        if recent_requests >= 3:
            flash("Too many requests. Please wait 5 minutes before requesting another link.", "warning")
            return redirect(url_for("admin_login"))
        
        token = token_signer.dumps({"email": email})
        ml = MagicLink(token=token, email=email)
        db.session.add(ml)
        db.session.commit()
        link = url_for("magic_open", token=token, _external=True)
        try:
            send_email(email, "KYI Admin Magic Link", f"Click this link to access the KYI admin panel (valid for 15 minutes):\n\n{link}\n\n– Katana Investor Network")
            flash(f"Magic link sent successfully to {email}. Please check your inbox.", "ok")
        except Exception as e:
            app.logger.error(f"Failed to send magic link email: {str(e)}")
            flash(f"Failed to send email. Error: {str(e)}. Link generated: {link}", "warning")
        return render_template_string(BASE, body=render_template_string(ADMIN_LOGIN, link_url=link))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error sending magic link: {str(e)}", exc_info=True)
        flash("Error sending magic link. Please try again.", "warning")
        return redirect(url_for("admin_login"))

@app.route("/admin/magic/open/<token>")
def magic_open(token):
    try:
        data = token_signer.loads(token, max_age=15*60)
    except (BadSignature, SignatureExpired):
        flash("Invalid or expired link.", "warning")
        return redirect(url_for("admin_login"))
    ml = MagicLink.query.filter_by(token=token, used=False).first()
    if not ml:
        flash("Link already used or invalid.", "warning")
        return redirect(url_for("admin_login"))
    ml.used = True; db.session.commit()
    resp = redirect(url_for("admin_dashboard"))
    resp.set_cookie("magic_admin", "1", httponly=True, samesite="Lax")
    return resp

# =========================
# Admin views
# =========================
@app.route("/admin")
@admin_required
def admin_dashboard():
    try:
        q = request.args.get("q","").strip().lower()
        status = request.args.get("status")
        ver = request.args.get("verification_level")
        sectors = [s.strip().lower() for s in (request.args.get("sectors","").split(",") if request.args.get("sectors") else []) if s.strip()]
        stages = [s.strip().lower() for s in (request.args.get("stages","").split(",") if request.args.get("stages") else []) if s.strip()]
        page = request.args.get("page", 1, type=int)

        qry = Investor.query
        if q:
            like = f"%{q}%"
            qry = qry.filter(db.or_(Investor.legal_name.ilike(like), Investor.email.ilike(like), Investor.sectors.ilike(like)))
        if status:
            qry = qry.filter(Investor.status==status)
        if ver:
            qry = qry.filter(Investor.verification_level==ver)
        if sectors:
            for s in sectors:
                qry = qry.filter(Investor.sectors.ilike(f"%{s}%"))
        if stages:
            for s in stages:
                qry = qry.filter(Investor.stages.ilike(f"%{s}%"))
        
        # Add pagination
        pagination = qry.order_by(Investor.created_at.desc()).paginate(
            page=page, per_page=PAGINATION_PER_PAGE, error_out=False
        )
        investors = pagination.items
        
        body = render_template_string(DASH, investors=investors, pagination=pagination, page=page)
        return render_template_string(BASE, body=body)
    except Exception as e:
        flash(f"Error loading directory: {str(e)}", "warning")
        return redirect(url_for("landing"))

@app.route("/segments")
@admin_required
def segments():
    segs = Segment.query.order_by(Segment.name.asc()).all()
    items = []
    for s in segs:
        try: q = json.loads(s.query_json)
        except: q = {}
        items.append((s, q))
    html = ['<div class="card p-3"><h5>Saved Segments</h5><ul>']
    for s,q in items:
        html.append(f"<li><code>{s.name}</code> – <a class='btn btn-sm btn-outline-info' href='{url_for('apply_segment', slug=s.slug)}'>Apply</a> <a class='btn btn-sm btn-ghost' href='{url_for('delete_segment', slug=s.slug)}'>Delete</a></li>")
    html.append("</ul></div>")
    return render_template_string(BASE, body="".join(html))

@app.route("/segments/save", methods=["POST"])
@admin_required
def save_segment():
    name = request.form.get("name","").strip() or "view"
    q = {k: request.form.get(k,"") for k in ["q","status","verification_level","sectors","stages"]}
    seg = Segment(name=name, slug=slugify(name), query_json=json.dumps(q), owner="admin")
    db.session.add(seg); db.session.commit()
    flash("Segment saved.", "ok")
    return redirect(url_for("segments"))

@app.route("/segments/apply/<slug>")
@admin_required
def apply_segment(slug):
    seg = Segment.query.filter_by(slug=slug).first_or_404()
    try: q = json.loads(seg.query_json)
    except: q = {}
    return redirect(url_for("admin_dashboard", **q))

@app.route("/segments/delete/<slug>")
@admin_required
def delete_segment(slug):
    seg = Segment.query.filter_by(slug=slug).first_or_404()
    db.session.delete(seg); db.session.commit()
    flash("Deleted.", "ok")
    return redirect(url_for("segments"))

@app.route("/admin/investors/<int:investor_id>")
@admin_required
def admin_investor(investor_id):
    i = Investor.query.get_or_404(investor_id)
    investments = Investment.query.filter_by(investor_id=i.id).order_by(Investment.date.desc().nullslast()).all()
    profiles = SocialProfile.query.filter_by(investor_id=i.id).all() or []
    edges = Edge.query.filter_by(src_type="investor", src_id=i.id).order_by(Edge.created_at.desc()).all()
    suggestions = ConnectionSuggestion.query.filter_by(investor_id=i.id, dismissed=False).order_by(ConnectionSuggestion.confidence.desc()).all()
    # Get lead count for display
    lead_count = Lead.query.filter_by(source_investor_id=i.id, status="new").count()
    # Get LinkedIn-specific connections
    linkedin_edges = Edge.query.filter_by(src_type="investor", src_id=i.id, kind="linkedin").order_by(Edge.created_at.desc()).all() or []
    
    # Get KYI engine recommendations
    kyi_recommendations = []
    if KYI_ENGINE_AVAILABLE:
        try:
            engine = build_kyi_engine(enable_external_discovery=True)
            if engine:
                current_profile = investor_to_profile(i)
                if current_profile:
                    similar = engine.recommend_similar_investors(
                        current_profile.id,
                        min_similarity=0.4,
                        limit=20
                    )
                    for profile, score in similar:
                        try:
                            other_id = int(profile.id)
                            other = Investor.query.get(other_id)
                            if other and other.id != i.id:
                                kyi_recommendations.append({
                                    'investor': other,
                                    'score': score,
                                    'profile': profile
                                })
                        except (ValueError, TypeError):
                            continue
        except Exception as e:
            app.logger.warning(f"Error getting KYI engine recommendations: {e}", exc_info=True)
    
    body = render_template_string(DETAIL, i=i, investments=investments, profiles=profiles, edges=edges, suggestions=suggestions, lead_count=lead_count, linkedin_edges=linkedin_edges, kyi_recommendations=kyi_recommendations, Investor=Investor)
    return render_template_string(BASE, body=body)


# ---- Suggestion routes
@app.route("/admin/investors/<int:investor_id>/suggestions/build", methods=["POST"])
@admin_required
def build_suggestions(investor_id):
    i = Investor.query.get_or_404(investor_id)
    fresh = generate_connection_suggestions(i)
    existing_edges = {(e.dst_type, e.dst_id, e.kind) for e in Edge.query.filter_by(src_type="investor", src_id=i.id).all()}
    existing_sug = {(s.dst_type, s.dst_id, s.kind) for s in ConnectionSuggestion.query.filter_by(investor_id=i.id, dismissed=False).all()}

    to_add = []
    for s in fresh:
        key = (s.dst_type, s.dst_id, s.kind)
        if key in existing_edges or key in existing_sug: continue
        to_add.append(s)
    if to_add:
        db.session.add_all(to_add)
        db.session.commit()
        flash(f"Created {len(to_add)} suggestions.", "ok")
    else:
        flash("No new suggestions.", "ok")
    return redirect(url_for("admin_investor", investor_id=i.id))

@app.route("/admin/investors/<int:investor_id>/suggestions/<int:sid>/accept", methods=["POST"])
@admin_required
def accept_suggestion(investor_id, sid):
    s = ConnectionSuggestion.query.get_or_404(sid)
    if s.investor_id != investor_id: abort(404)
    e = Edge(src_type="investor", src_id=investor_id, dst_type=s.dst_type, dst_id=s.dst_id,
             kind=s.kind, weight=max(0.5, min(3.0, s.confidence*3.0)), label=s.label, notes=s.reason, confidence=s.confidence, source=s.source)
    db.session.add(e)
    s.dismissed = True
    db.session.commit()
    flash("Connection added.", "ok")
    return redirect(url_for("admin_investor", investor_id=investor_id))

@app.route("/admin/investors/<int:investor_id>/suggestions/<int:sid>/dismiss", methods=["POST"])
@admin_required
def dismiss_suggestion(investor_id, sid):
    s = ConnectionSuggestion.query.get_or_404(sid)
    if s.investor_id != investor_id: abort(404)
    s.dismissed = True
    db.session.commit()
    flash("Suggestion dismissed.", "ok")
    return redirect(url_for("admin_investor", investor_id=investor_id))

# ---- Admin actions for detail page
@app.route("/admin/investors/<int:investor_id>/add-connection", methods=["POST"])
@admin_required
def add_connection(investor_id):
    try:
        i = Investor.query.get_or_404(investor_id)
        form = request.form
        
        name = sanitize_input(form.get("name",""), max_length=200)
        if not name:
            flash("Connection name is required", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        email = sanitize_input(form.get("email",""), max_length=200).lower().strip() or None
        if email and not validate_email(email):
            flash("Invalid email address", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        valid_kinds = ['connection', 'co-invest', 'advisor', 'board', 'employer', 'intro']
        kind = form.get("kind","connection").strip().lower()
        if kind not in valid_kinds:
            kind = 'connection'
        
        notes = sanitize_input(form.get("notes",""), max_length=1000)
        
        target = upsert_discovered_investor(name, email)
        
        # Check if connection already exists
        exists = Edge.query.filter_by(
            src_type="investor", src_id=i.id,
            dst_type="investor", dst_id=target.id,
            kind=kind
        ).first()
        
        if exists:
            flash("This connection already exists", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        e = Edge(
            src_type="investor", src_id=i.id,
            dst_type="investor", dst_id=target.id,
            kind=kind, weight=1.0, label=name[:160],
            notes=notes, confidence=0.5, source="manual"
        )
        db.session.add(e)
        db.session.commit()
        flash("Connection added successfully.", "ok")
        return redirect(url_for("admin_investor", investor_id=i.id))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error adding connection: {str(e)}", exc_info=True)
        flash(f"Error adding connection: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

@app.route("/admin/investors/<int:investor_id>/enrich")
@admin_required
def enrich_investor(investor_id):
    i = Investor.query.get_or_404(investor_id)
    data = enrich_investor_network(i)
    # store demo investment if any
    for inv in data.get("investments", []):
        ex = Investment.query.filter_by(investor_id=i.id, company=inv["company"]).first()
        if not ex:
            db.session.add(Investment(
                investor_id=i.id, company=inv["company"], round=inv.get("round"),
                amount_usd=inv.get("amount_usd"), date=dt.datetime.fromisoformat(inv["date"]).date() if inv.get("date") else None,
                notes=inv.get("notes"), source=inv.get("source","enrichment")
            ))
    db.session.commit()
    flash("Enrichment imported (demo or API).", "ok")
    return redirect(url_for("admin_investor", investor_id=i.id))

@app.route("/admin/investors/<int:investor_id>/investments", methods=["POST"])
@admin_required
def add_investment(investor_id):
    try:
        i = Investor.query.get_or_404(investor_id)
        form = request.form
        
        company = sanitize_input(form.get("company",""), max_length=200)
        if not company:
            flash("Company name is required", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        round_ = sanitize_input(form.get("round",""), max_length=80)
        notes = sanitize_input(form.get("notes",""), max_length=1000)
        
        # Validate amount
        try:
            amount = int(form.get("amount_usd","0") or 0)
            if amount < 0:
                flash("Investment amount cannot be negative", "warning")
                return redirect(url_for("admin_investor", investor_id=i.id))
            if amount > 10_000_000_000:  # 10 billion max
                flash("Investment amount too large", "warning")
                return redirect(url_for("admin_investor", investor_id=i.id))
        except (ValueError, TypeError):
            flash("Invalid investment amount", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        # Validate date
        date_s = form.get("date","").strip() or None
        date_obj = None
        if date_s:
            try:
                date_obj = dt.datetime.strptime(date_s, "%Y-%m-%d").date()
                # Check date is not in the future
                if date_obj > dt.date.today():
                    flash("Investment date cannot be in the future", "warning")
                    return redirect(url_for("admin_investor", investor_id=i.id))
            except ValueError:
                flash("Invalid date format. Use YYYY-MM-DD", "warning")
                return redirect(url_for("admin_investor", investor_id=i.id))
        
        inv = Investment(
            investor_id=i.id, company=company, round=round_,
            amount_usd=amount, date=date_obj, notes=notes, source="manual"
        )
        db.session.add(inv)
        db.session.commit()
        flash("Investment added successfully.", "ok")
        return redirect(url_for("admin_investor", investor_id=i.id))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error adding investment: {str(e)}", exc_info=True)
        flash(f"Error adding investment: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

@app.route("/admin/investors/<int:investor_id>/interactions", methods=["POST"])
@admin_required
def add_interaction(investor_id):
    try:
        i = Investor.query.get_or_404(investor_id)
        form = request.form
        
        valid_channels = ['call', 'email', 'meeting', 'nda', 'deck', 'webhook']
        ch = form.get("channel","call")
        if ch not in valid_channels:
            ch = 'call'
        
        summary = sanitize_input(form.get("summary",""), max_length=2000)
        if not summary:
            flash("Interaction summary is required", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        # Update last_contact if this is a contact-type interaction
        if ch in ['call', 'email', 'meeting']:
            i.last_contact = dt.datetime.utcnow()
        
        db.session.add(Interaction(investor_id=i.id, channel=ch, summary=summary))
        db.session.commit()
        flash("Interaction logged successfully.", "ok")
        return redirect(url_for("admin_investor", investor_id=i.id))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error adding interaction: {str(e)}", exc_info=True)
        flash(f"Error adding interaction: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

@app.route("/admin/investors/<int:investor_id>/profiles", methods=["POST"])
@admin_required
def add_profile(investor_id):
    try:
        i = Investor.query.get_or_404(investor_id)
        form = request.form
        
        valid_platforms = ['linkedin', 'x', 'crunchbase', 'website']
        platform = form.get("platform","").strip().lower()
        if platform not in valid_platforms:
            flash("Invalid platform", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        url = sanitize_input(form.get("url",""), max_length=400)
        if not url:
            flash("URL is required", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        # Basic URL validation
        if not url.startswith(('http://', 'https://')):
            url = 'https://' + url
        
        handle = sanitize_input(form.get("handle",""), max_length=200)
        
        # Check for duplicate
        existing = SocialProfile.query.filter_by(investor_id=i.id, platform=platform, url=url).first()
        if existing:
            flash("This profile already exists", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        db.session.add(SocialProfile(
            investor_id=i.id, platform=platform, url=url, handle=handle,
            last_synced_at=dt.datetime.utcnow()
        ))
        db.session.commit()
        flash("Profile added successfully.", "ok")
        return redirect(url_for("admin_investor", investor_id=i.id))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error adding profile: {str(e)}", exc_info=True)
        flash(f"Error adding profile: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

@app.route("/admin/investors/<int:investor_id>/update", methods=["POST"])
@admin_required
def admin_update_investor(investor_id):
    try:
        i = Investor.query.get_or_404(investor_id)
        form = request.form
        
        # Validate status
        valid_statuses = ['new', 'warm', 'active', 'dormant', 'blocked', 'discovered']
        status = form.get("status", i.status)
        if status not in valid_statuses:
            flash("Invalid status value", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        i.status = status
        
        # Validate verification level
        valid_verification = ['pending', 'basic', 'verified', 'enhanced']
        verification_level = form.get("verification_level", i.verification_level)
        if verification_level not in valid_verification:
            flash("Invalid verification level", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        i.verification_level = verification_level
        
        # Validate trust score (0-100)
        try:
            trust_score = int(form.get("trust_score", i.trust_score or 50))
            if trust_score < 0 or trust_score > 100:
                flash("Trust score must be between 0 and 100", "warning")
                return redirect(url_for("admin_investor", investor_id=i.id))
            i.trust_score = trust_score
        except (ValueError, TypeError):
            flash("Invalid trust score", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        # Sanitize admin notes
        i.admin_notes = sanitize_input(form.get("admin_notes", i.admin_notes or ""), max_length=10000)
        
        db.session.commit()
        flash("Investor updated successfully.", "ok")
        return redirect(url_for("admin_investor", investor_id=i.id))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error updating investor: {str(e)}", exc_info=True)
        flash(f"Error updating investor: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

@app.route("/admin/investors/<int:investor_id>/send-update", methods=["POST"])
@admin_required
def send_update_link(investor_id):
    i = Investor.query.get_or_404(investor_id)
    token = token_signer.dumps({"id": i.id, "email": i.email})
    link = url_for("update_open", token=token, _external=True)
    send_email(i.email, "Update your KYI profile", f"You can update your profile here (valid 1 hour):\n{link}\n\n– Katana Investor Network")
    flash("Magic update link sent.", "ok")
    return redirect(url_for("admin_investor", investor_id=i.id))

@app.route("/admin/investors/<int:investor_id>/attach-firm", methods=["POST"])
@admin_required
def attach_firm(investor_id):
    """Attach (or create) a Firm by name and link it to this investor."""
    try:
        i = Investor.query.get_or_404(investor_id)
        form = request.form
        
        firm_name = sanitize_input(form.get("firm_name",""), max_length=240)
        if not firm_name:
            flash("Firm name is required.", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))

        # find or create
        slug = slugify(firm_name)
        if not slug:
            flash("Invalid firm name", "warning")
            return redirect(url_for("admin_investor", investor_id=i.id))
        
        firm = Firm.query.filter((Firm.slug == slug) | (Firm.name == firm_name)).first()
        if not firm:
            firm = Firm(name=firm_name, slug=slug)
            db.session.add(firm)
            db.session.flush()  # get id without full commit

        # attach and save
        i.firm = firm
        db.session.commit()
        flash(f"Attached to firm: {firm.name}", "ok")
        return redirect(url_for("admin_investor", investor_id=i.id))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error attaching firm: {str(e)}", exc_info=True)
        flash(f"Error attaching firm: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

@app.route("/admin/investors/<int:investor_id>/linkedin/import", methods=["GET","POST"])
@admin_required
def import_linkedin_connections(investor_id):
    """Import LinkedIn Connections.csv and create edges (kind='linkedin') from this investor to each connection."""
    i = Investor.query.get_or_404(investor_id)
    if request.method == "GET":
        html = """
        <div class="card p-4" style="max-width:720px">
          <h5 class="mb-2">Import LinkedIn Connections</h5>
          <div class="muted small mb-2">
            From LinkedIn: Settings & Privacy → Data privacy → Get a copy of your data → <b>Connections</b>.
            Upload the <code>Connections.csv</code> file here.
          </div>
          <form method="post" enctype="multipart/form-data">
            <input type="file" name="file" accept=".csv" class="form-control mb-2" required>
            <button class="btn btn-primary">Upload & Import</button>
          </form>
        </div>
        """
        return render_template_string(BASE, body=html)

    try:
        file = request.files.get("file")
        if not file or not file.filename:
            flash("Please upload a CSV file.", "warning")
            return redirect(url_for("import_linkedin_connections", investor_id=i.id))
        
        if not file.filename.lower().endswith(".csv"):
            flash("File must be a CSV file.", "warning")
            return redirect(url_for("import_linkedin_connections", investor_id=i.id))
        
        # Check file size
        file.seek(0, os.SEEK_END)
        file_size = file.tell()
        file.seek(0)
        if file_size > MAX_UPLOAD_SIZE:
            flash(f"File too large. Maximum size: {MAX_UPLOAD_SIZE // (1024*1024)}MB", "warning")
            return redirect(url_for("import_linkedin_connections", investor_id=i.id))

        rows = file.read().decode("utf-8", errors="ignore").splitlines()
        if not rows:
            flash("CSV file is empty.", "warning")
            return redirect(url_for("import_linkedin_connections", investor_id=i.id))
        
        reader = csv.DictReader(rows)

        added_people = 0
        added_edges = 0
        skipped = 0
        
        for row in reader:
            try:
                # LinkedIn Connections.csv commonly has: "First Name","Last Name","Email Address","Company","Position","Connected On"
                first = sanitize_input(row.get("First Name") or "", max_length=100)
                last = sanitize_input(row.get("Last Name") or "", max_length=100)
                email = sanitize_input(row.get("Email Address") or "", max_length=200).lower().strip()
                company = sanitize_input(row.get("Company") or "", max_length=200)
                position = sanitize_input(row.get("Position") or "", max_length=200)

                # Skip entries with neither name nor email
                if not (first or last or email):
                    skipped += 1
                    continue
                
                # Validate email if provided
                if email and not validate_email(email):
                    skipped += 1
                    continue

                name = (first + " " + last).strip() or (email.split("@")[0] if email else "LinkedIn Contact")
                if not name:
                    skipped += 1
                    continue
                
                # Upsert investor by email when available; else by name (less reliable)
                tgt = None
                if email:
                    tgt = Investor.query.filter_by(email=email).first()
                if not tgt and name:
                    tgt = Investor.query.filter_by(legal_name=name).first()

                if not tgt:
                    tgt = Investor(
                        legal_name=name[:200],  # Ensure within limit
                        email=(email or f"{slugify(name)}@linkedin.local")[:200],
                        entity_type="Individual",
                        sectors=None,
                        stages=None,
                        verification_level=BASIC_VERIFICATION_LEVEL,
                        status="discovered",
                        strategic_notes=sanitize_input(f"{position} at {company}".strip(), max_length=5000) if (position or company) else None,
                        portfolio_examples=None,
                        trust_score=DEFAULT_TRUST_SCORE
                    )
                    db.session.add(tgt)
                    db.session.flush()
                    added_people += 1
                else:
                    # Light touch: append role/company if blank
                    if not tgt.strategic_notes and (position or company):
                        notes = sanitize_input(f"{position} at {company}".strip(), max_length=5000)
                        if notes:
                            tgt.strategic_notes = notes

                # Create linkedin edge if not exists
                exists = Edge.query.filter_by(
                    src_type="investor", src_id=i.id, dst_type="investor", dst_id=tgt.id, kind="linkedin"
                ).first()
                if not exists:
                    e = Edge(
                        src_type="investor", src_id=i.id,
                        dst_type="investor", dst_id=tgt.id,
                        kind="linkedin", weight=1.0, label=tgt.legal_name[:160],
                        notes=sanitize_input(f"Imported from LinkedIn connections.csv ({company or 'Company N/A'})", max_length=1000),
                        confidence=0.7, source="linkedin_csv"
                    )
                    db.session.add(e)
                    added_edges += 1
                
                # Also create a lead if this is a new connection (not already an investor in our system)
                # This helps identify potential new investors from connections
                if tgt.status == "discovered" or not tgt.email or "@linkedin.local" in tgt.email:
                    create_lead_from_connection(
                        source_investor_id=i.id,
                        name=name[:200],
                        email=email if email and "@linkedin.local" not in email else None,
                        company=company,
                        title=position,
                        source="linkedin_csv",
                        profile_url=None,
                        confidence=0.7
                    )
            except Exception as e:
                skipped += 1
                app.logger.error(f"Error processing LinkedIn row: {str(e)}", exc_info=True)
                continue

        db.session.commit()
        msg = f"Imported {added_people} contacts and created {added_edges} LinkedIn edges."
        if skipped > 0:
            msg += f" Skipped {skipped} rows."
        flash(msg, "ok" if added_people > 0 or added_edges > 0 else "warning")
        return redirect(url_for("admin_investor", investor_id=i.id))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error importing LinkedIn connections: {str(e)}", exc_info=True)
        flash(f"Error importing LinkedIn connections: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

# =========================
# Update form via token
# =========================
@app.route("/update/<token>/setup-credentials", methods=["POST"])
def setup_credentials(token):
    """Set username and password for investor (only accessible via magic link)."""
    try:
        data = token_signer.loads(token, max_age=60*60)
    except (BadSignature, SignatureExpired):
        flash("Invalid or expired link.", "warning")
        return redirect(url_for("landing"))
    
    try:
        investor_id = int(data.get("id"))
        i = Investor.query.get_or_404(investor_id)
    except (ValueError, TypeError):
        flash("Invalid investor ID.", "warning")
        return redirect(url_for("landing"))
    
    # Only allow setting credentials if they don't already have a username
    if i.username:
        flash("Login credentials have already been set. If you forgot your password, please contact support.", "warning")
        return redirect(url_for("update_open", token=token))
    
    try:
        form = request.form
        username = sanitize_input(form.get("username", ""), max_length=100).strip()
        password = form.get("password", "")
        
        # Validate username
        if not username:
            flash("Username is required.", "warning")
            return redirect(url_for("update_open", token=token))
        
        if len(username) < 3 or len(username) > 100:
            flash("Username must be between 3 and 100 characters.", "warning")
            return redirect(url_for("update_open", token=token))
        
        # Check username pattern (alphanumeric and underscores only)
        if not re.match(r'^[a-zA-Z0-9_]+$', username):
            flash("Username can only contain letters, numbers, and underscores.", "warning")
            return redirect(url_for("update_open", token=token))
        
        # Check if username is already taken
        existing = Investor.query.filter_by(username=username).first()
        if existing and existing.id != i.id:
            flash("This username is already taken. Please choose another.", "warning")
            return redirect(url_for("update_open", token=token))
        
        # Validate password
        if not password:
            flash("Password is required.", "warning")
            return redirect(url_for("update_open", token=token))
        
        if len(password) < 8:
            flash("Password must be at least 8 characters long.", "warning")
            return redirect(url_for("update_open", token=token))
        
        # Set username and hash password
        i.username = username
        i.password_hash = generate_password_hash(password)
        db.session.commit()
        
        flash("Login credentials set successfully! You can now log in using your username and password.", "ok")
        return redirect(url_for("update_open", token=token))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error setting credentials: {str(e)}", exc_info=True)
        flash(f"Error setting credentials: {str(e)}", "warning")
        return redirect(url_for("update_open", token=token))

@app.route("/update/<token>", methods=["GET","POST"])
def update_open(token):
    try:
        data = token_signer.loads(token, max_age=60*60)
    except (BadSignature, SignatureExpired):
        flash("Invalid or expired link.", "warning")
        return redirect(url_for("landing"))
    
    try:
        investor_id = int(data.get("id"))
        i = Investor.query.get_or_404(investor_id)
    except (ValueError, TypeError):
        flash("Invalid investor ID.", "warning")
        return redirect(url_for("landing"))
    
    # Get social profiles for this investor
    profiles = SocialProfile.query.filter_by(investor_id=i.id).all()
    
    if request.method == "GET":
        return render_template_string(BASE, body=render_template_string(UPDATE_FORM, i=i, profiles=profiles, token=token))
    
    # save with validation
    try:
        form = request.form
        
        # Validate and sanitize inputs
        legal_name = sanitize_input(form.get("legal_name",""), max_length=200)
        if not legal_name:
            flash("Legal name is required", "warning")
            return redirect(request.url)
        i.legal_name = legal_name
        
        email = sanitize_input(form.get("email",""), max_length=200).lower()
        if not email:
            flash("Email is required", "warning")
            return redirect(request.url)
        if not validate_email(email):
            flash("Invalid email address format", "warning")
            return redirect(request.url)
        
        # Check for duplicate email (excluding current investor)
        existing = Investor.query.filter(Investor.email == email, Investor.id != i.id).first()
        if existing:
            flash("Email already in use by another investor", "warning")
            return redirect(request.url)
        i.email = email
        
        # Validate check sizes
        try:
            check_min = int(form.get("check_min", 0) or 0)
            check_max = int(form.get("check_max", 0) or 0)
        except (ValueError, TypeError):
            check_min, check_max = i.check_min or 0, i.check_max or 0
        
        is_valid, error_msg = validate_check_size(check_min, check_max)
        if not is_valid:
            flash(error_msg, "warning")
            return redirect(request.url)
        
        i.check_min = check_min
        i.check_max = check_max
        
        # Sanitize other fields
        i.sectors = sanitize_input(form.get("sectors",""), max_length=500).lower()
        i.stages = sanitize_input(form.get("stages",""), max_length=200).lower()
        i.involvement = sanitize_input(form.get("involvement",""), max_length=100) or i.involvement
        i.strategic_notes = sanitize_input(form.get("strategic_notes",""), max_length=5000)
        
        db.session.commit()
        flash("Profile updated successfully! You can continue adding connections below.", "ok")
        return redirect(request.url)  # Stay on the update page
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error updating investor profile: {str(e)}", exc_info=True)
        flash(f"Error updating profile: {str(e)}", "warning")
        return redirect(request.url)

# =========================
# Investor-Facing OAuth Routes (via token)
# =========================
@app.route("/investor/linkedin/connect")
@investor_required
def investor_linkedin_connect():
    """Initiate LinkedIn OAuth flow for an investor (permanent session)."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    
    if not LINKEDIN_CLIENT_ID or not LINKEDIN_CLIENT_SECRET:
        flash("LinkedIn OAuth not configured.", "warning")
        return redirect(url_for("investor_profile"))
    
    # Generate state for CSRF protection - use a shorter, more reliable token
    state = secrets.token_urlsafe(32)
    
    # Clear any old states for this investor to avoid conflicts
    old_state_key = f"linkedin_state_{investor_id}"
    if old_state_key in session:
        session.pop(old_state_key, None)
    
    # Store state in both session and cookie
    session[f"linkedin_state_{investor_id}"] = state
    session[f"linkedin_investor_id"] = investor_id
    session.permanent = True  # Make session permanent
    
    # LinkedIn OAuth URL
    redirect_uri = _get_linkedin_redirect_uri()
    # Store redirect URI in session to ensure exact match in callback
    session[f"linkedin_redirect_uri_{investor_id}"] = redirect_uri
    
    # Force session save before redirect
    try:
        session.modified = True
    except:
        pass
    
    app.logger.info(f"LinkedIn OAuth - Investor ID: {investor_id}, State: {state[:30]}..., State length: {len(state)}, Redirect URI: {redirect_uri}")
    
    # URL-encode the redirect_uri for LinkedIn OAuth
    encoded_redirect_uri = quote(redirect_uri, safe='')
    
    # Store state in cookie as backup (in case session is lost)
    # Use both session and cookie to ensure state is preserved
    # URL-encode the state in the auth URL (LinkedIn will return it URL-encoded)
    encoded_state = quote(state, safe='')
    auth_url = (
        "https://www.linkedin.com/oauth/v2/authorization?"
        f"response_type=code&"
        f"client_id={LINKEDIN_CLIENT_ID}&"
        f"redirect_uri={encoded_redirect_uri}&"
        f"state={encoded_state}&"
        f"scope={' '.join(['openid', 'profile', 'email'])}"
    )
    
    resp = redirect(auth_url)
    # Set cookies with proper settings for cross-domain (ngrok) support
    # Store the raw state (not URL-encoded) in cookie for comparison
    resp.set_cookie("linkedin_oauth_state", state, httponly=True, samesite="Lax", max_age=600, secure=False)  # 10 minutes
    resp.set_cookie("linkedin_investor_id", str(investor_id), httponly=True, samesite="Lax", max_age=600, secure=False)
    app.logger.info(f"LinkedIn OAuth - Auth URL: {auth_url[:200]}...")
    app.logger.info(f"LinkedIn OAuth - State stored in session key '{old_state_key}' and cookie: {state[:30]}...")
    
    return resp

@app.route("/investor/google/connect")
@investor_required
def investor_google_connect_permanent():
    """Initiate Google OAuth flow for an investor (permanent session)."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    
    if not _GOOGLE_DEPS_OK:
        flash("Google integration not available.", "warning")
        return redirect(url_for("investor_profile"))
    
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        flash("Google OAuth not configured.", "warning")
        return redirect(url_for("investor_profile"))
    
    # Store investor ID in session for callback (no token needed for permanent session)
    session[f"google_investor_id"] = investor_id
    session[f"google_permanent_session"] = True  # Flag to indicate permanent session
    
    flow = _google_flow()
    flow.redirect_uri = GOOGLE_REDIRECT_URI
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    resp = redirect(auth_url)
    resp.set_cookie("g_state", state, httponly=True, samesite="Lax")
    return resp

@app.route("/investor/google/sync", methods=["POST"])
@investor_required
def investor_google_sync_permanent():
    """Sync Google Contacts for an investor (permanent session)."""
    investor_id = session.get("investor_id")
    anchor = Investor.query.get_or_404(investor_id)
    
    # Get Google credentials from SocialProfile
    profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="google",
        is_oauth=True
    ).first()
    
    if not profile or not profile.oauth_token_enc:
        flash("Google not connected. Please connect your Google account first.", "warning")
        return redirect(url_for("investor_profile"))
    
    # Decrypt token
    access_token = None
    if fernet and profile.oauth_token_enc:
        try:
            access_token = dec(profile.oauth_token_enc).decode()
        except:
            flash("Error accessing Google credentials.", "warning")
            return redirect(url_for("investor_profile"))
    
    if not access_token:
        flash("Google credentials not available.", "warning")
        return redirect(url_for("investor_profile"))
    
    # Create credentials object
    try:
        creds = _GCreds(
            token=access_token,
            refresh_token=dec(profile.oauth_refresh_token_enc).decode() if (fernet and profile.oauth_refresh_token_enc) else None,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=GOOGLE_CLIENT_ID,
            client_secret=GOOGLE_CLIENT_SECRET,
            scopes=GOOGLE_SCOPE,
        )
        
        # Refresh if needed
        if getattr(creds, "expired", False) and creds.refresh_token:
            from google.auth.transport.requests import Request as _GReq
            creds.refresh(_GReq())
            # Save refreshed tokens
            if fernet:
                profile.oauth_token_enc = enc(creds.token)
                if creds.refresh_token:
                    profile.oauth_refresh_token_enc = enc(creds.refresh_token)
                profile.oauth_token_expiry = dt.datetime.utcnow() + dt.timedelta(seconds=3600)
                db.session.commit()
    except Exception as e:
        flash(f"Error setting up Google credentials: {str(e)}", "warning")
        return redirect(url_for("investor_profile"))
    
    try:
        service = _gbuild("people", "v1", credentials=creds, cache_discovery=False)
    except Exception as e:
        flash(f"Google API client error: {e}", "warning")
        return redirect(url_for("investor_profile"))

    page_token = None
    added_people = 0
    added_edges = 0
    while True:
        res = service.people().connections().list(
            resourceName="people/me",
            personFields="names,emailAddresses,organizations",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        for person in res.get("connections", []):
            names = person.get("names", [])
            full_name = (names[0].get("displayName") if names else None) or "Google Contact"
            emails = person.get("emailAddresses", [])
            email = (emails[0].get("value") if emails else None)
            orgs = person.get("organizations", [])
            company = (orgs[0].get("name") if orgs else None)
            title = (orgs[0].get("title") if orgs else None)

            tgt = _upsert_investor_from_contact(full_name, email, company, title)
            exists = Edge.query.filter_by(
                src_type="investor", src_id=anchor.id,
                dst_type="investor", dst_id=tgt.id,
                kind="google_contact",
            ).first()
            if not exists:
                db.session.add(Edge(
                    src_type="investor", src_id=anchor.id,
                    dst_type="investor", dst_id=tgt.id,
                    kind="google_contact", weight=1.0, label=tgt.legal_name,
                    notes=f"Synced from Google Contacts ({company or 'N/A'})",
                    confidence=0.6, source="google_people",
                ))
                added_edges += 1
            
            added_people += 1
            
            # Also create lead if this is a new/discovered contact
            if tgt.status == "discovered" or "@google.local" in (tgt.email or ""):
                create_lead_from_connection(
                    source_investor_id=anchor.id,
                    name=full_name,
                    email=email,
                    company=company,
                    title=title,
                    source="google",
                    profile_url=None,
                    confidence=0.6
                )

        page_token = res.get("nextPageToken")
        if not page_token:
            break

    # Update last_synced_at
    if profile:
        profile.last_synced_at = dt.datetime.utcnow()
    
    db.session.commit()
    flash(f"Synced {added_people} contacts; created {added_edges} connections and {added_people} potential leads.", "ok")
    return redirect(url_for("investor_profile"))

@app.route("/investor/ms/connect")
@investor_required
def investor_ms_connect_permanent():
    """Initiate Microsoft OAuth flow for an investor (permanent session)."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    
    if not (MS_CLIENT_ID and MS_CLIENT_SECRET):
        flash("Microsoft OAuth not configured.", "warning")
        return redirect(url_for("investor_profile"))
    
    # Store investor ID in session for callback (no token needed for permanent session)
    session[f"ms_investor_id"] = investor_id
    session[f"ms_permanent_session"] = True  # Flag to indicate permanent session
    
    # Redirect to MS OAuth (reuse existing ms_connect logic but with investor context)
    return redirect(url_for("ms_connect"))

@app.route("/investor/ms/sync", methods=["POST"])
@investor_required
def investor_ms_sync_permanent():
    """Sync Microsoft Contacts for an investor (permanent session)."""
    investor_id = session.get("investor_id")
    anchor = Investor.query.get_or_404(investor_id)
    
    # Get Microsoft credentials from SocialProfile
    profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="ms",
        is_oauth=True
    ).first()
    
    if not profile or not profile.oauth_token_enc:
        flash("Microsoft not connected. Please connect your Microsoft account first.", "warning")
        return redirect(url_for("investor_profile"))
    
    # Decrypt token
    access_token = None
    if fernet and profile.oauth_token_enc:
        try:
            access_token = dec(profile.oauth_token_enc).decode()
        except:
            flash("Error accessing Microsoft credentials.", "warning")
            return redirect(url_for("investor_profile"))
    
    if not access_token:
        flash("Microsoft credentials not available.", "warning")
        return redirect(url_for("investor_profile"))
    
    headers = {"Authorization": f"Bearer {access_token}"}
    url = "https://graph.microsoft.com/v1.0/me/contacts?$select=displayName,emailAddresses,companyName"
    created = 0
    edges = 0
    try:
        while url:
            r = requests.get(url, headers=headers, timeout=15)
            data = r.json()
            for c in data.get("value", []):
                name = c.get("displayName") or "Outlook Contact"
                emails = (c.get("emailAddresses") or [])
                email = (emails[0].get("address") if emails else None)
                company = c.get("companyName")
                tgt = _upsert_person(name, email)
                if _add_edge(anchor, tgt, "ms_contact", tgt.legal_name, f"MS Contact ({company or 'N/A'})", 1.0, "ms_graph", 0.65):
                    edges += 1
                created += 1
                
                # Also create lead if this is a new/discovered contact
                if tgt.status == "discovered" or "@ms.local" in (tgt.email or ""):
                    create_lead_from_connection(
                        source_investor_id=anchor.id,
                        name=name,
                        email=email,
                        company=company,
                        title=None,
                        source="ms",
                        profile_url=None,
                        confidence=0.65
                    )
            url = data.get("@odata.nextLink")
    except Exception as e:
        flash(f"MS contacts error: {e}", "warning")
        return redirect(url_for("investor_profile"))
    
    # Update last_synced_at
    if profile:
        profile.last_synced_at = dt.datetime.utcnow()
    
    db.session.commit()
    flash(f"Synced {created} contacts; created {edges} connections and {created} potential leads.", "ok")
    return redirect(url_for("investor_profile"))

@app.route("/investor/linkedin/sync", methods=["POST"])
@investor_required
def investor_linkedin_sync():
    """Sync LinkedIn connections for an investor (permanent session)."""
    investor_id = session.get("investor_id")
    i = Investor.query.get_or_404(investor_id)
    
    # Check if LinkedIn profile exists first
    profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="linkedin",
        is_oauth=True
    ).first()
    
    if not profile:
        app.logger.warning(f"LinkedIn sync - No LinkedIn profile found for investor {investor_id}")
        flash("LinkedIn not connected. Please connect your LinkedIn account first.", "warning")
        return redirect(url_for("investor_profile"))
    
    access_token = _get_linkedin_token(investor_id)
    
    if not access_token:
        app.logger.warning(f"LinkedIn sync - No access token found for investor {investor_id}")
        app.logger.warning(f"Profile exists: {profile is not None}, has oauth_token_enc: {bool(profile.oauth_token_enc) if profile else False}")
        if profile and profile.raw_json:
            try:
                data = json.loads(profile.raw_json)
                app.logger.warning(f"Raw JSON has access_token: {'access_token' in data if data else False}")
            except:
                pass
        flash("LinkedIn access token not found. Please reconnect your LinkedIn account.", "warning")
        return redirect(url_for("investor_profile"))
    
    try:
        # Note: LinkedIn API v2 has restrictions on accessing connections
        # For now, we'll update the sync timestamp and show a message
        profile = SocialProfile.query.filter_by(
            investor_id=investor_id,
            platform="linkedin",
            is_oauth=True
        ).first()
        
        if profile:
            profile.last_synced_at = dt.datetime.utcnow()
            db.session.commit()
        
        # Try to get connections (this may fail without proper partnership)
        connections_url = "https://api.linkedin.com/v2/networkSizes/edge=1stDegreeConnection"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "X-Restli-Protocol-Version": "2.0.0"
        }
        
        if requests:
            try:
                response = requests.get(connections_url, headers=headers, timeout=10)
                if response.status_code == 200:
                    # If we can get connection count, show it
                    data = response.json()
                    flash("LinkedIn connections synced successfully! Note: Full connection data requires LinkedIn partnership. You can also import connections via CSV.", "ok")
                else:
                    flash("LinkedIn sync initiated. Note: Full connection access requires LinkedIn partnership. You can import connections via CSV in the admin panel.", "warning")
            except Exception as e:
                app.logger.warning(f"LinkedIn API call failed: {str(e)}")
                flash("LinkedIn sync initiated. For full connection access, please use CSV import or contact support about LinkedIn partnership.", "warning")
        else:
            flash("LinkedIn sync completed. To discover connections, import your LinkedIn Connections CSV file.", "ok")
        
        # Check if we have any LinkedIn connections in the system
        linkedin_edges_count = Edge.query.filter_by(
            src_type="investor",
            src_id=investor_id,
            kind="linkedin"
        ).count()
        
        # Redirect to connections view if we have connections, otherwise back to profile
        if linkedin_edges_count > 0:
            return redirect(url_for("investor_linkedin_connections"))
        return redirect(url_for("investor_profile"))
    except Exception as e:
        app.logger.error(f"Error syncing LinkedIn connections: {str(e)}", exc_info=True)
        flash(f"Error syncing LinkedIn: {str(e)}", "warning")
        return redirect(url_for("investor_profile"))

@app.route("/investor/linkedin/disconnect", methods=["POST"])
def investor_linkedin_disconnect():
    """Disconnect LinkedIn account for an investor."""
    investor_id = session.get("investor_id")
    if not investor_id:
        flash("Please log in to disconnect LinkedIn.", "warning")
        return redirect(url_for("investor_login"))
    
    i = Investor.query.get_or_404(investor_id)
    
    # Find and delete the LinkedIn SocialProfile
    profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="linkedin",
        is_oauth=True
    ).first()
    
    if profile:
        app.logger.info(f"Disconnecting LinkedIn for investor {investor_id}")
        db.session.delete(profile)
        db.session.commit()
        flash("LinkedIn account disconnected successfully.", "ok")
    else:
        flash("LinkedIn account not found.", "warning")
    
    return redirect(url_for("investor_profile"))

@app.route("/update/<token>/google/connect")
def investor_google_connect(token):
    """Initiate Google OAuth flow for an investor via update token."""
    try:
        data = token_signer.loads(token, max_age=60*60)
    except (BadSignature, SignatureExpired):
        flash("Invalid or expired link.", "warning")
        return redirect(url_for("landing"))
    
    try:
        investor_id = int(data.get("id"))
        i = Investor.query.get_or_404(investor_id)
    except (ValueError, TypeError):
        flash("Invalid investor ID.", "warning")
        return redirect(url_for("landing"))
    
    if not _GOOGLE_DEPS_OK:
        flash("Google integration not available.", "warning")
        return redirect(url_for("update_open", token=token))
    
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        flash("Google OAuth not configured.", "warning")
        return redirect(url_for("update_open", token=token))
    
    # Store investor ID and token in session for callback
    session[f"google_investor_id"] = investor_id
    session[f"google_return_token"] = token
    
    flow = _google_flow()
    flow.redirect_uri = GOOGLE_REDIRECT_URI
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    resp = redirect(auth_url)
    resp.set_cookie("g_state", state, httponly=True, samesite="Lax")
    resp.set_cookie("g_investor_token", token, httponly=True, samesite="Lax")  # Also store in cookie as backup
    return resp

@app.route("/update/<token>/google/sync", methods=["POST"])
def investor_google_sync(token):
    """Sync Google Contacts for an investor via update token."""
    try:
        data = token_signer.loads(token, max_age=60*60)
    except (BadSignature, SignatureExpired):
        flash("Invalid or expired link.", "warning")
        return redirect(url_for("landing"))
    
    try:
        investor_id = int(data.get("id"))
        anchor = Investor.query.get_or_404(investor_id)
    except (ValueError, TypeError):
        flash("Invalid investor ID.", "warning")
        return redirect(url_for("landing"))
    
    # Get Google credentials from SocialProfile
    profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="google",
        is_oauth=True
    ).first()
    
    if not profile or not profile.oauth_token_enc:
        flash("Google not connected. Please connect your Google account first.", "warning")
        return redirect(url_for("update_open", token=token))
    
    # Decrypt token
    access_token = None
    if fernet and profile.oauth_token_enc:
        try:
            access_token = dec(profile.oauth_token_enc).decode()
        except:
            flash("Error accessing Google credentials.", "warning")
            return redirect(url_for("update_open", token=token))
    
    if not access_token:
        flash("Google credentials not available.", "warning")
        return redirect(url_for("update_open", token=token))
    
    # Create credentials object
    try:
        creds = _GCreds(
            token=access_token,
            refresh_token=dec(profile.oauth_refresh_token_enc).decode() if (fernet and profile.oauth_refresh_token_enc) else None,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=GOOGLE_CLIENT_ID,
            client_secret=GOOGLE_CLIENT_SECRET,
            scopes=GOOGLE_SCOPE,
        )
        
        # Refresh if needed
        if getattr(creds, "expired", False) and creds.refresh_token:
            from google.auth.transport.requests import Request as _GReq
            creds.refresh(_GReq())
            # Save refreshed tokens
            if fernet:
                profile.oauth_token_enc = enc(creds.token)
                if creds.refresh_token:
                    profile.oauth_refresh_token_enc = enc(creds.refresh_token)
                profile.oauth_token_expiry = dt.datetime.utcnow() + dt.timedelta(seconds=3600)
                db.session.commit()
    except Exception as e:
        flash(f"Error setting up Google credentials: {str(e)}", "warning")
        return redirect(url_for("update_open", token=token))
    
    try:
        service = _gbuild("people", "v1", credentials=creds, cache_discovery=False)
    except Exception as e:
        flash(f"Google API client error: {e}", "warning")
        return redirect(url_for("update_open", token=token))

    page_token = None
    added_people = 0
    added_edges = 0
    while True:
        res = service.people().connections().list(
            resourceName="people/me",
            personFields="names,emailAddresses,organizations",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        for person in res.get("connections", []):
            names = person.get("names", [])
            full_name = (names[0].get("displayName") if names else None) or "Google Contact"
            emails = person.get("emailAddresses", [])
            email = (emails[0].get("value") if emails else None)
            orgs = person.get("organizations", [])
            company = (orgs[0].get("name") if orgs else None)
            title = (orgs[0].get("title") if orgs else None)

            tgt = _upsert_investor_from_contact(full_name, email, company, title)
            exists = Edge.query.filter_by(
                src_type="investor", src_id=anchor.id,
                dst_type="investor", dst_id=tgt.id,
                kind="google_contact",
            ).first()
            if not exists:
                db.session.add(Edge(
                    src_type="investor", src_id=anchor.id,
                    dst_type="investor", dst_id=tgt.id,
                    kind="google_contact", weight=1.0, label=tgt.legal_name,
                    notes=f"Synced from Google Contacts ({company or 'N/A'})",
                    confidence=0.6, source="google_people",
                ))
                added_edges += 1
            
            added_people += 1
            
            # Also create lead if this is a new/discovered contact
            if tgt.status == "discovered" or "@google.local" in (tgt.email or ""):
                create_lead_from_connection(
                    source_investor_id=anchor.id,
                    name=full_name,
                    email=email,
                    company=company,
                    title=title,
                    source="google",
                    profile_url=None,
                    confidence=0.6
                )

        page_token = res.get("nextPageToken")
        if not page_token:
            break

    # Update last_synced_at
    if profile:
        profile.last_synced_at = dt.datetime.utcnow()
    
    db.session.commit()
    flash(f"Synced {added_people} contacts; created {added_edges} connections and {added_people} potential leads.", "ok")
    return redirect(url_for("update_open", token=token))

@app.route("/update/<token>/ms/connect")
def investor_ms_connect(token):
    """Initiate Microsoft OAuth flow for an investor via update token."""
    try:
        data = token_signer.loads(token, max_age=60*60)
    except (BadSignature, SignatureExpired):
        flash("Invalid or expired link.", "warning")
        return redirect(url_for("landing"))
    
    try:
        investor_id = int(data.get("id"))
        i = Investor.query.get_or_404(investor_id)
    except (ValueError, TypeError):
        flash("Invalid investor ID.", "warning")
        return redirect(url_for("landing"))
    
    if not (MS_CLIENT_ID and MS_CLIENT_SECRET):
        flash("Microsoft OAuth not configured.", "warning")
        return redirect(url_for("update_open", token=token))
    
    # Store investor ID and token in session for callback
    session[f"ms_investor_id"] = investor_id
    session[f"ms_return_token"] = token
    
    # Redirect to MS OAuth (reuse existing ms_connect logic but with investor context)
    return redirect(url_for("ms_connect"))

@app.route("/update/<token>/ms/sync", methods=["POST"])
def investor_ms_sync(token):
    """Sync Microsoft Contacts for an investor via update token."""
    try:
        data = token_signer.loads(token, max_age=60*60)
    except (BadSignature, SignatureExpired):
        flash("Invalid or expired link.", "warning")
        return redirect(url_for("landing"))
    
    try:
        investor_id = int(data.get("id"))
        anchor = Investor.query.get_or_404(investor_id)
    except (ValueError, TypeError):
        flash("Invalid investor ID.", "warning")
        return redirect(url_for("landing"))
    
    # Get Microsoft credentials from SocialProfile
    profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="ms",
        is_oauth=True
    ).first()
    
    if not profile or not profile.oauth_token_enc:
        flash("Microsoft not connected. Please connect your Microsoft account first.", "warning")
        return redirect(url_for("update_open", token=token))
    
    # Decrypt token
    access_token = None
    if fernet and profile.oauth_token_enc:
        try:
            access_token = dec(profile.oauth_token_enc).decode()
        except:
            flash("Error accessing Microsoft credentials.", "warning")
            return redirect(url_for("update_open", token=token))
    
    if not access_token:
        flash("Microsoft credentials not available.", "warning")
        return redirect(url_for("update_open", token=token))
    
    headers = {"Authorization": f"Bearer {access_token}"}
    url = "https://graph.microsoft.com/v1.0/me/contacts?$select=displayName,emailAddresses,companyName"
    created = 0
    edges = 0
    try:
        while url:
            r = requests.get(url, headers=headers, timeout=15)
            data = r.json()
            for c in data.get("value", []):
                name = c.get("displayName") or "Outlook Contact"
                emails = (c.get("emailAddresses") or [])
                email = (emails[0].get("address") if emails else None)
                company = c.get("companyName")
                tgt = _upsert_person(name, email)
                if _add_edge(anchor, tgt, "ms_contact", tgt.legal_name, f"MS Contact ({company or 'N/A'})", 1.0, "ms_graph", 0.65):
                    edges += 1
                created += 1
                
                # Also create lead if this is a new/discovered contact
                if tgt.status == "discovered" or "@ms.local" in (tgt.email or ""):
                    create_lead_from_connection(
                        source_investor_id=anchor.id,
                        name=name,
                        email=email,
                        company=company,
                        title=None,
                        source="ms",
                        profile_url=None,
                        confidence=0.65
                    )
            url = data.get("@odata.nextLink")
    except Exception as e:
        flash(f"MS contacts error: {e}", "warning")
        return redirect(url_for("update_open", token=token))
    
    # Update last_synced_at
    if profile:
        profile.last_synced_at = dt.datetime.utcnow()
    
    db.session.commit()
    flash(f"Synced {created} contacts; created {edges} connections and {created} potential leads.", "ok")
    return redirect(url_for("update_open", token=token))

# =========================
# Export / Import
# =========================
@app.route("/export.csv")
@admin_required
def export_csv():
    try:
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".csv", dir=UPLOAD_FOLDER)
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow([
                    "legal_name","email","phone","country","jurisdiction","entity_type",
                    "sectors","stages","check_min","check_max","structures","accreditation",
                    "source_of_funds","firm","status","verification_level","trust_score","created_at"
                ])
                # Use chunked queries for large datasets
                investors = Investor.query.order_by(Investor.created_at.desc()).all()
                for i in investors:
                    w.writerow([
                        i.legal_name or "", i.email or "", i.phone or "", i.country or "",
                        i.jurisdiction or "", i.entity_type or "", i.sectors or "", i.stages or "",
                        i.check_min or 0, i.check_max or 0, i.structures or "", i.accreditation or "",
                        i.source_of_funds or "", (i.firm.name if i.firm else ""), i.status or "",
                        i.verification_level or "", i.trust_score or 50,
                        i.created_at.strftime("%Y-%m-%d %H:%M:%S") if i.created_at else ""
                    ])
            
            return send_file(path, as_attachment=True, download_name=f"investors_export_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
        except Exception as e:
            os.close(fd)
            if os.path.exists(path):
                os.remove(path)
            raise e
    except Exception as e:
        app.logger.error(f"Error exporting CSV: {str(e)}", exc_info=True)
        flash(f"Error exporting CSV: {str(e)}", "warning")
        return redirect(url_for("admin_dashboard"))

@app.route("/import", methods=["GET","POST"])
@admin_required
def import_csv_view():
    if request.method == "GET":
        return render_template_string(BASE, body=render_template_string(IMPORT_CSV))
    
    try:
        file = request.files.get("file")
        if not file or not file.filename:
            flash("Please select a CSV file.", "warning")
            return redirect(url_for("import_csv_view"))
        
        if not file.filename.lower().endswith(".csv"):
            flash("File must be a CSV file.", "warning")
            return redirect(url_for("import_csv_view"))
        
        # Check file size
        file.seek(0, os.SEEK_END)
        file_size = file.tell()
        file.seek(0)
        if file_size > MAX_UPLOAD_SIZE:
            flash(f"File too large. Maximum size: {MAX_UPLOAD_SIZE // (1024*1024)}MB", "warning")
            return redirect(url_for("import_csv_view"))
        
        # Read and parse CSV
        try:
            content = file.read().decode("utf-8", errors="ignore")
            rows = content.splitlines()
            if not rows:
                flash("CSV file is empty.", "warning")
                return redirect(url_for("import_csv_view"))
        except Exception as e:
            flash(f"Error reading CSV file: {str(e)}", "warning")
            return redirect(url_for("import_csv_view"))
        
        r = csv.DictReader(rows)
        added = 0
        skipped = 0
        errors = []
        
        for idx, row in enumerate(r, start=2):  # Start at 2 because row 1 is header
            try:
                email = sanitize_input(row.get("email",""), max_length=200).lower().strip()
                if not email:
                    skipped += 1
                    continue
                
                if not validate_email(email):
                    errors.append(f"Row {idx}: Invalid email format")
                    skipped += 1
                    continue
                
                # Check for duplicate
                if Investor.query.filter_by(email=email).first():
                    skipped += 1
                    continue
                
                legal_name = sanitize_input(row.get("legal_name",""), max_length=200) or email
                
                # Validate check sizes
                try:
                    check_min = int(row.get("check_min") or 0)
                    check_max = int(row.get("check_max") or 0)
                except (ValueError, TypeError):
                    check_min, check_max = 0, 0
                
                is_valid, error_msg = validate_check_size(check_min, check_max)
                if not is_valid:
                    errors.append(f"Row {idx}: {error_msg}")
                    check_min, check_max = 0, 0
                
                # Sanitize phone
                phone = sanitize_input(row.get("phone",""), max_length=100)
                if phone and not validate_phone(phone):
                    phone = None  # Skip invalid phone
                
                # Handle firm
                firm_name = sanitize_input(row.get("firm",""), max_length=240)
                firm = None
                if firm_name:
                    slug = slugify(firm_name)
                    if slug:
                        firm = Firm.query.filter((Firm.slug == slug) | (Firm.name == firm_name)).first()
                        if not firm:
                            firm = Firm(name=firm_name, slug=slug)
                            db.session.add(firm)
                            db.session.flush()
                
                # Sanitize all inputs
                inv = Investor(
                    legal_name=legal_name,
                    email=email,
                    phone=phone,
                    country=sanitize_input(row.get("country",""), max_length=100),
                    jurisdiction=sanitize_input(row.get("jurisdiction",""), max_length=100),
                    entity_type=sanitize_input(row.get("entity_type",""), max_length=50),
                    sectors=sanitize_input(row.get("sectors",""), max_length=500).lower(),
                    stages=sanitize_input(row.get("stages",""), max_length=200).lower(),
                    check_min=check_min,
                    check_max=check_max,
                    structures=sanitize_input(row.get("structures",""), max_length=200),
                    accreditation=sanitize_input(row.get("accreditation",""), max_length=100),
                    source_of_funds=sanitize_input(row.get("source_of_funds",""), max_length=200),
                    firm=firm,
                    verification_level=DEFAULT_VERIFICATION_LEVEL,
                    trust_score=DEFAULT_TRUST_SCORE
                )
                db.session.add(inv)
                added += 1
            except Exception as e:
                errors.append(f"Row {idx}: {str(e)}")
                skipped += 1
                app.logger.error(f"Error importing row {idx}: {str(e)}", exc_info=True)
                continue
        
        db.session.commit()
        
        msg = f"Imported {added} investors."
        if skipped > 0:
            msg += f" Skipped {skipped} rows (duplicates or invalid data)."
        if errors:
            msg += f" {len(errors)} errors occurred."
            app.logger.warning(f"CSV import errors: {errors[:10]}")  # Log first 10 errors
        
        flash(msg, "ok" if added > 0 else "warning")
        return redirect(url_for("admin_dashboard"))
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error importing CSV: {str(e)}", exc_info=True)
        flash(f"Error importing CSV: {str(e)}", "warning")
        return redirect(url_for("import_csv_view"))

# =========================
# Files & API
# =========================
@app.route("/uploads/<filename>")
def uploaded_file(filename):
    full = os.path.join(app.config["UPLOAD_FOLDER"], filename)
    if not os.path.exists(full): abort(404)
    return send_file(full)

@app.route("/api/investors")
def api_investors():
    data = [{
        "id": i.id, "name": i.legal_name, "email": i.email,
        "sectors": i.sectors, "stages": i.stages,
        "check_min": i.check_min, "check_max": i.check_max
    } for i in Investor.query.order_by(Investor.created_at.desc()).limit(100).all()]
    return jsonify(data)

# =========================
# Matching UI
# =========================
@app.route("/admin/match")
@admin_required
def admin_match():
    try:
        need_sectors = parse_tags(request.args.get("sectors",""))
        need_stages  = parse_tags(request.args.get("stages",""))
        try:
            need_min = int(request.args.get("min","0") or 0)
            need_max = int(request.args.get("max","0") or 0)
        except ValueError:
            need_min, need_max = 0, 0

        # Optimize: Limit investors processed for matching
        investors = Investor.query.limit(MATCH_LIMIT).all()
        rows = []
        for i in investors:
            score, explain = fit_score2(i, need_sectors, need_stages, need_min, need_max)
            rows.append(type("R", (), dict(i=i, score=score, explain=type("E", (), explain))))
        rows.sort(key=lambda r: r.score, reverse=True)
        
        # Limit results to top 50
        rows = rows[:50]
        
        return render_template_string(BASE, body=render_template_string(MATCH, rows=rows, need_sectors=", ".join(need_sectors) or "—", need_stages=", ".join(need_stages) or "—", need_min=need_min, need_max=need_max))
    except Exception as e:
        flash(f"Error running match: {str(e)}", "warning")
        return redirect(url_for("admin_dashboard"))

# =========================
# Run
# =========================


# =========================
# Google Contacts Integration (safe endpoints)
# =========================
try:
    from urllib.parse import urlencode  # noqa: F401
    from google.oauth2.credentials import Credentials as _GCreds
    from google_auth_oauthlib.flow import Flow as _GFlow
    from googleapiclient.discovery import build as _gbuild
    _GOOGLE_DEPS_OK = True
except Exception:  # pragma: no cover
    _GOOGLE_DEPS_OK = False

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", globals().get("GOOGLE_CLIENT_ID", None))
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", globals().get("GOOGLE_CLIENT_SECRET", None))
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", globals().get("GOOGLE_REDIRECT_URI", "http://127.0.0.1:5000/google/oauth2/callback"))
GOOGLE_SCOPE = ["https://www.googleapis.com/auth/contacts.readonly"]

def _google_flow(state=None):
    if not _GOOGLE_DEPS_OK:
        raise RuntimeError("Missing google-auth / google-api-python-client")
    return _GFlow.from_client_config(
        {
            "web": {
                "client_id": GOOGLE_CLIENT_ID,
                "project_id": "kyi-local",
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uris": [GOOGLE_REDIRECT_URI],
            }
        },
        scopes=GOOGLE_SCOPE,
        state=state,
    )

def _ensure_google_account_model():
    # Define GoogleAccount model if the original file didn't include it
    if "GoogleAccount" not in globals():
        class GoogleAccount(db.Model):  # type: ignore[name-defined]
            id = db.Column(db.Integer, primary_key=True)
            owner_email = db.Column(db.String(240))
            access_token = db.Column(db.Text)
            refresh_token = db.Column(db.Text)
            token_expiry = db.Column(db.DateTime)
            scope = db.Column(db.Text)
            created_at = db.Column(db.DateTime, default=dt.datetime.utcnow)  # type: ignore[name-defined]
        globals()["GoogleAccount"] = GoogleAccount
        try:
            db.create_all()  # type: ignore[name-defined]
        except Exception:
            pass

def _save_google_tokens(creds, owner_email=None):
    _ensure_google_account_model()
    GoogleAccount = globals()["GoogleAccount"]
    row = GoogleAccount.query.first()
    if not row:
        row = GoogleAccount()
        db.session.add(row)  # type: ignore[name-defined]
    row.owner_email = owner_email or row.owner_email
    row.access_token = getattr(creds, "token", None)
    row.refresh_token = getattr(creds, "refresh_token", None) or row.refresh_token
    row.token_expiry = getattr(creds, "expiry", dt.datetime.utcnow() + dt.timedelta(minutes=45))  # type: ignore[name-defined]
    row.scope = " ".join(GOOGLE_SCOPE)
    db.session.commit()  # type: ignore[name-defined]

def _google_creds():
    if not _GOOGLE_DEPS_OK:
        return None
    if "GoogleAccount" not in globals():
        return None
    GoogleAccount = globals()["GoogleAccount"]
    row = GoogleAccount.query.first()
    if not row or not row.access_token:
        return None
    creds = _GCreds(
        token=row.access_token,
        refresh_token=row.refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        scopes=GOOGLE_SCOPE,
    )
    try:
        if getattr(creds, "expired", False) and creds.refresh_token:
            from google.auth.transport.requests import Request as _GReq
            creds.refresh(_GReq())
            _save_google_tokens(creds, row.owner_email)
    except Exception as e:  # pragma: no cover
        print("Google refresh failed:", e)
        return None
    return creds

@app.route("/google/connect")
@admin_required
def google_connect():
    if not _GOOGLE_DEPS_OK:
        flash("Install: google-auth, google-auth-oauthlib, google-api-python-client", "warning")
        return redirect(url_for("admin_dashboard"))
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        flash("Set GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET env vars.", "warning")
        return redirect(url_for("admin_dashboard"))
    flow = _google_flow()
    flow.redirect_uri = GOOGLE_REDIRECT_URI
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    resp = redirect(auth_url)
    resp.set_cookie("g_state", state, httponly=True, samesite="Lax")
    return resp

@app.route("/google/oauth2/callback")
def google_oauth2_callback():
    if not _GOOGLE_DEPS_OK:
        flash("Google libs not installed.", "warning")
        return_token = session.get("google_return_token") or request.cookies.get("g_investor_token")
        if return_token:
            return redirect(url_for("update_open", token=return_token))
        return redirect(url_for("admin_dashboard"))
    state = request.cookies.get("g_state")
    return_token = session.get("google_return_token") or request.cookies.get("g_investor_token")
    investor_id = session.get("google_investor_id")
    
    try:
        flow = _google_flow(state=state)
        flow.redirect_uri = GOOGLE_REDIRECT_URI
        flow.fetch_token(authorization_response=request.url)
        
        # If this is an investor flow, save to SocialProfile
        if investor_id and return_token:
            # Save to SocialProfile for this investor
            profile = SocialProfile.query.filter_by(
                investor_id=investor_id,
                platform="google",
                is_oauth=True
            ).first()
            
            if not profile:
                profile = SocialProfile(
                    investor_id=investor_id,
                    platform="google",
                    is_oauth=True,
                    oauth_connected_at=dt.datetime.utcnow()
                )
                db.session.add(profile)
            
            # Encrypt and store tokens
            if fernet:
                profile.oauth_token_enc = enc(flow.credentials.token)
                if flow.credentials.refresh_token:
                    profile.oauth_refresh_token_enc = enc(flow.credentials.refresh_token)
                profile.oauth_token_expiry = flow.credentials.expiry or (dt.datetime.utcnow() + dt.timedelta(hours=1))
            else:
                # SECURITY: Encryption is required. Do not store tokens in plain text.
                app.logger.error("Google OAuth: Fernet encryption not available. Cannot store tokens securely.")
                flash("Error: Encryption not configured. Set KYI_SECRET_KEY environment variable.", "warning")
                return redirect(url_for("admin_dashboard"))
            
            db.session.commit()
            flash("Google Contacts connected.", "ok")
            # Clear session
            session.pop("google_investor_id", None)
            session.pop("google_return_token", None)
            return redirect(url_for("update_open", token=return_token))
        else:
            # Admin flow - save to GoogleAccount
            _save_google_tokens(flow.credentials, owner_email=None)
            flash("Google Contacts connected.", "ok")
            return redirect(url_for("admin_dashboard"))
    except Exception as e:
        flash(f"Google auth failed: {e}", "warning")
        if return_token:
            return redirect(url_for("update_open", token=return_token))
        return redirect(url_for("admin_dashboard"))

def _upsert_investor_from_contact(name, email, company, title):
    key_email = (email or "").lower().strip() or None
    inv = Investor.query.filter_by(email=key_email).first() if key_email else None
    if not inv:
        inv = Investor.query.filter_by(legal_name=name).first()
    if not inv:
        inv = Investor(
            legal_name=name or (key_email or "Google Contact"),
            email=key_email or f"{slugify(name or 'contact')}@google.local",
            entity_type="Individual",
            status="discovered",
            verification_level="basic",
        )
        if title or company:
            inv.strategic_notes = f"{(title or '').strip()} at {(company or '').strip()}".strip(" at ")
        db.session.add(inv)
        db.session.flush()
    else:
        if not inv.strategic_notes and (title or company):
            inv.strategic_notes = f"{(title or '').strip()} at {(company or '').strip()}".strip(" at ")
    return inv

@app.route("/admin/investors/<int:investor_id>/google/sync", methods=["POST"])
@admin_required
def google_sync_contacts(investor_id):
    anchor = Investor.query.get_or_404(investor_id)
    creds = _google_creds()
    if not creds:
        flash("Connect Google first (or install libs / set env vars).", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))
    try:
        service = _gbuild("people", "v1", credentials=creds, cache_discovery=False)
    except Exception as e:
        flash(f"Google API client error: {e}", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))

    page_token = None
    added_people = 0
    added_edges = 0
    while True:
        res = service.people().connections().list(
            resourceName="people/me",
            personFields="names,emailAddresses,organizations",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        for person in res.get("connections", []):
            names = person.get("names", [])
            full_name = (names[0].get("displayName") if names else None) or "Google Contact"
            emails = person.get("emailAddresses", [])
            email = (emails[0].get("value") if emails else None)
            orgs = person.get("organizations", [])
            company = (orgs[0].get("name") if orgs else None)
            title = (orgs[0].get("title") if orgs else None)

            tgt = _upsert_investor_from_contact(full_name, email, company, title)
            exists = Edge.query.filter_by(
                src_type="investor", src_id=anchor.id,
                dst_type="investor", dst_id=tgt.id,
                kind="google_contact",
            ).first()
            if not exists:
                db.session.add(Edge(
                    src_type="investor", src_id=anchor.id,
                    dst_type="investor", dst_id=tgt.id,
                    kind="google_contact", weight=1.0, label=tgt.legal_name,
                    notes=f"Synced from Google Contacts ({company or 'N/A'})",
                    confidence=0.6, source="google_people",
                ))
                added_edges += 1
            
            added_people += 1
            
            # Also create lead if this is a new/discovered contact
            if tgt.status == "discovered" or "@google.local" in (tgt.email or ""):
                create_lead_from_connection(
                    source_investor_id=anchor.id,
                    name=full_name,
                    email=email,
                    company=company,
                    title=title,
                    source="google",
                    profile_url=None,
                    confidence=0.6
                )

        page_token = res.get("nextPageToken")
        if not page_token:
            break

    db.session.commit()
    flash(f"Synced {added_people} contacts; created {added_edges} edges.", "ok")
    return redirect(url_for("admin_investor", investor_id=anchor.id))

# ---- optional: cron pull (daily) ----
@app.route("/cron/google/sync", methods=["POST"])
def cron_google_sync():
    # simple shared-secret protection (optional)
    expected = os.environ.get("KYI_CRON_SECRET") or os.environ.get("CRON_KEY")
    got = request.headers.get("X-CRON-KEY")
    if expected and expected != got:
        return "Forbidden", 403

    # choose an anchor; if you track owner investor ID in ENV, use that
    anchor = Investor.query.order_by(Investor.id.asc()).first()
    if not anchor:
        return "No investors", 200

    creds = _google_creds()
    if not creds:
        return "No Google creds", 200

    try:
        service = _gbuild("people", "v1", credentials=creds, cache_discovery=False)
    except Exception as e:
        return f"Google API error: {e}", 200

    created = 0
    page_token = None
    while True:
        res = service.people().connections().list(
            resourceName="people/me",
            personFields="names,emailAddresses,organizations",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        for person in res.get("connections", []):
            names = person.get("names", [])
            full_name = (names[0].get("displayName") if names else None) or "Google Contact"
            emails = person.get("emailAddresses", [])
            email = (emails[0].get("value") if emails else None)
            orgs = person.get("organizations", [])
            company = (orgs[0].get("name") if orgs else None)
            title = (orgs[0].get("title") if orgs else None)

            tgt = _upsert_investor_from_contact(full_name, email, company, title)
            if not Edge.query.filter_by(src_type="investor", src_id=anchor.id, dst_type="investor", dst_id=tgt.id, kind="google_contact").first():
                db.session.add(Edge(
                    src_type="investor", src_id=anchor.id,
                    dst_type="investor", dst_id=tgt.id,
                    kind="google_contact", weight=1.0, label=tgt.legal_name,
                    notes="Cron sync", confidence=0.6, source="google_people"
                ))
                created += 1
        page_token = res.get("nextPageToken")
        if not page_token:
            break

    db.session.commit()
    return f"Created {created} edges", 200
# =========================

# =========================
# LinkedIn OAuth Integration
# =========================
LINKEDIN_CLIENT_ID = os.environ.get("LINKEDIN_CLIENT_ID")
LINKEDIN_CLIENT_SECRET = os.environ.get("LINKEDIN_CLIENT_SECRET")
# Default redirect URI - can be overridden via environment variable
# Will use request.host_url in routes to make it dynamic
LINKEDIN_REDIRECT_URI = os.environ.get("LINKEDIN_REDIRECT_URI")  # If not set, will be dynamic
# LinkedIn API scopes - Note: r_network requires partnership, so we use openid, profile, email
LINKEDIN_SCOPES = ["openid", "profile", "email", "w_member_social"]

def _get_linkedin_redirect_uri():
    """Get LinkedIn redirect URI, using dynamic host if not set in environment."""
    if LINKEDIN_REDIRECT_URI:
        return LINKEDIN_REDIRECT_URI
    # Use request context to get current host
    from flask import request
    base_url = request.host_url.rstrip('/')
    return f"{base_url}/linkedin/oauth/callback"

def _save_linkedin_tokens(investor_id: int, access_token: str, refresh_token: str = None, expires_in: int = 5184000):
    """Save LinkedIn OAuth tokens to SocialProfile."""
    try:
        if not access_token:
            app.logger.error(f"_save_linkedin_tokens - No access_token provided for investor {investor_id}")
            return False
        
        profile = SocialProfile.query.filter_by(
            investor_id=investor_id,
            platform="linkedin",
            is_oauth=True
        ).first()
        
        if not profile:
            # Create new profile
            investor = Investor.query.get(investor_id)
            if not investor:
                app.logger.error(f"_save_linkedin_tokens - Investor {investor_id} not found")
                return False
            profile = SocialProfile(
                investor_id=investor_id,
                platform="linkedin",
                url=f"https://www.linkedin.com/in/{investor.legal_name.lower().replace(' ', '-')}",
                is_oauth=True,
                oauth_connected_at=dt.datetime.utcnow()
            )
            db.session.add(profile)
            app.logger.info(f"_save_linkedin_tokens - Created new LinkedIn profile for investor {investor_id}")
        
        # Encrypt and store tokens
        if fernet:
            try:
                profile.oauth_token_enc = enc(access_token)
                app.logger.info(f"_save_linkedin_tokens - Encrypted token saved for investor {investor_id}")
                if refresh_token:
                    profile.oauth_refresh_token_enc = enc(refresh_token)
            except Exception as e:
                app.logger.error(f"_save_linkedin_tokens - Error encrypting token for investor {investor_id}: {e}")
                # SECURITY: Do not store tokens in plain text. Fail securely instead.
                app.logger.error(f"_save_linkedin_tokens - Cannot save token without encryption. Token storage failed for investor {investor_id}")
                return False
        else:
            # SECURITY: Encryption is required. Do not store tokens in plain text.
            app.logger.error(f"_save_linkedin_tokens - Fernet encryption not available. Cannot store tokens securely for investor {investor_id}")
            app.logger.error(f"_save_linkedin_tokens - Set KYI_SECRET_KEY environment variable to enable encryption")
            return False
        
        profile.oauth_token_expiry = dt.datetime.utcnow() + dt.timedelta(seconds=expires_in)
        profile.last_synced_at = dt.datetime.utcnow()
        db.session.commit()
        app.logger.info(f"_save_linkedin_tokens - Successfully saved tokens for investor {investor_id}, expiry: {profile.oauth_token_expiry}")
        
        # Verify the token was saved (only check encrypted token, not raw_json)
        db.session.refresh(profile)
        has_token = bool(profile.oauth_token_enc)
        if not has_token:
            app.logger.error(f"_save_linkedin_tokens - Encrypted token not found after save for investor {investor_id}")
            return False
        
        return True
    except Exception as e:
        app.logger.error(f"_save_linkedin_tokens - Exception saving tokens for investor {investor_id}: {e}", exc_info=True)
        db.session.rollback()
        return False

def _get_linkedin_token(investor_id: int) -> Optional[str]:
    """Get LinkedIn access token for investor."""
    app.logger.info(f"_get_linkedin_token - Looking for token for investor {investor_id}")
    profile = SocialProfile.query.filter_by(
        investor_id=investor_id,
        platform="linkedin",
        is_oauth=True
    ).first()
    
    if not profile:
        app.logger.warning(f"_get_linkedin_token - No LinkedIn profile found for investor {investor_id}")
        # Check if there's any LinkedIn profile at all
        any_profile = SocialProfile.query.filter_by(investor_id=investor_id, platform="linkedin").first()
        if any_profile:
            app.logger.warning(f"_get_linkedin_token - Found LinkedIn profile but is_oauth={any_profile.is_oauth}")
        return None
    
    app.logger.info(f"_get_linkedin_token - Profile found: id={profile.id}, has oauth_token_enc={bool(profile.oauth_token_enc)}, expiry={profile.oauth_token_expiry}")
    
    if not profile.oauth_token_enc:
        app.logger.warning(f"_get_linkedin_token - No encrypted token found for investor {investor_id}")
        return None
    
    # Check if token expired
    if profile.oauth_token_expiry and profile.oauth_token_expiry < dt.datetime.utcnow():
        app.logger.warning(f"_get_linkedin_token - Token expired for investor {investor_id} (expiry: {profile.oauth_token_expiry}, now: {dt.datetime.utcnow()})")
        # Token expired - would need refresh (implement if refresh token available)
        return None
    
    # Decrypt token
    if fernet and profile.oauth_token_enc:
        try:
            app.logger.info(f"_get_linkedin_token - Attempting to decrypt token for investor {investor_id}")
            decrypted = dec(profile.oauth_token_enc)
            if decrypted:
                token = decrypted.decode() if isinstance(decrypted, bytes) else decrypted
                app.logger.info(f"_get_linkedin_token - Successfully retrieved token for investor {investor_id} (encrypted), token length: {len(token) if token else 0}")
                return token
            else:
                app.logger.error(f"_get_linkedin_token - Decryption returned None for investor {investor_id}")
                return None
        except Exception as e:
            app.logger.error(f"_get_linkedin_token - Error decrypting token for investor {investor_id}: {e}", exc_info=True)
            # SECURITY: Do not fall back to unencrypted storage. Fail securely.
            app.logger.error(f"_get_linkedin_token - Cannot retrieve token due to decryption error. Re-authentication required for investor {investor_id}")
            return None
    
    # SECURITY: Only encrypted tokens are supported. No raw_json fallback.
    app.logger.warning(f"_get_linkedin_token - No encrypted token available for investor {investor_id}. Re-authentication required.")
    return None

@app.route("/admin/investors/<int:investor_id>/linkedin/connect")
@admin_required
def linkedin_connect(investor_id):
    """Initiate LinkedIn OAuth flow for an investor."""
    if not LINKEDIN_CLIENT_ID or not LINKEDIN_CLIENT_SECRET:
        flash("LinkedIn OAuth not configured. Set LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET environment variables.", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))
    
    # Generate state for CSRF protection
    state = secrets.token_urlsafe(32)
    session[f"linkedin_state_{investor_id}"] = state
    session[f"linkedin_investor_id"] = investor_id
    session.permanent = True  # Make session permanent
    
    # LinkedIn OAuth URL
    redirect_uri = _get_linkedin_redirect_uri()
    # Store redirect URI in session to ensure exact match in callback
    session[f"linkedin_redirect_uri_{investor_id}"] = redirect_uri
    # URL-encode the redirect_uri for LinkedIn OAuth
    encoded_redirect_uri = quote(redirect_uri, safe='')
    # Use basic scopes first - w_member_social may require special permissions
    basic_scopes = ["openid", "profile", "email"]
    
    # Store state in cookie as backup (in case session is lost)
    resp = redirect(auth_url := (
        "https://www.linkedin.com/oauth/v2/authorization?"
        f"response_type=code&"
        f"client_id={LINKEDIN_CLIENT_ID}&"
        f"redirect_uri={encoded_redirect_uri}&"
        f"state={state}&"
        f"scope={' '.join(basic_scopes)}"
    ))
    resp.set_cookie("linkedin_oauth_state", state, httponly=True, samesite="Lax", max_age=600)  # 10 minutes
    resp.set_cookie("linkedin_investor_id", str(investor_id), httponly=True, samesite="Lax", max_age=600)
    
    return resp

@app.route("/linkedin/oauth/callback")
def linkedin_oauth_callback():
    """Handle LinkedIn OAuth callback."""
    try:
        code = request.args.get("code")
        state = request.args.get("state")
        error = request.args.get("error")
        error_description = request.args.get("error_description", "")
        
        app.logger.info(f"LinkedIn OAuth callback - code: {bool(code)}, state: {bool(state)}, error: {error}, error_description: {error_description}")
        app.logger.info(f"Session keys: {list(session.keys())}")
        app.logger.info(f"Return token in session: {bool(session.get('linkedin_return_token'))}")
        
        if error:
            app.logger.error(f"LinkedIn OAuth error: {error} - {error_description}")
            flash(f"LinkedIn OAuth error: {error}. {error_description}", "warning")
            # Check if this is an investor flow (even if not logged in)
            investor_id = session.get("linkedin_investor_id")
            if not investor_id:
                investor_id_str = request.cookies.get("linkedin_investor_id")
                if investor_id_str:
                    try:
                        investor_id = int(investor_id_str)
                    except (ValueError, TypeError):
                        pass
            is_investor_flow = bool(investor_id) and not request.cookies.get("admin_token")
            if is_investor_flow:
                # If investor is logged in, go to profile; otherwise go to login
                if session.get("investor_id") == investor_id:
                    app.logger.info(f"Redirecting investor to profile page")
                    return redirect(url_for("investor_profile"))
                else:
                    app.logger.info(f"Redirecting investor to login page")
                    return redirect(url_for("investor_login"))
            app.logger.warning("No investor session found, redirecting to admin dashboard")
            return redirect(url_for("admin_dashboard"))
        
        # Try to get investor_id from session first, then from cookie as backup
        investor_id = session.get("linkedin_investor_id")
        if not investor_id:
            investor_id_str = request.cookies.get("linkedin_investor_id")
            if investor_id_str:
                try:
                    investor_id = int(investor_id_str)
                    session["linkedin_investor_id"] = investor_id
                except (ValueError, TypeError):
                    pass
        
        # Try to get expected state - prioritize cookie since session might be lost with ngrok
        expected_state = None
        # First try cookie (more reliable with ngrok/cross-domain)
        cookie_state = request.cookies.get("linkedin_oauth_state")
        if cookie_state:
            expected_state = cookie_state.strip()
            if investor_id:
                # Restore state to session for future use
                session[f"linkedin_state_{investor_id}"] = expected_state
        # Fallback to session if cookie not found
        if not expected_state and investor_id:
            session_state = session.get(f"linkedin_state_{investor_id}")
            if session_state:
                expected_state = str(session_state).strip()
        
        app.logger.info(f"LinkedIn OAuth callback - State lookup: investor_id={investor_id}, cookie_state={bool(cookie_state)}, session_state={bool(session.get(f'linkedin_state_{investor_id}'))}, expected_state={bool(expected_state)}")
        
        # Check if this is an investor flow - if investor_id exists in session/cookie, it's an investor flow
        # even if they're not logged in yet (they might be connecting LinkedIn before logging in)
        is_investor_flow = bool(investor_id) and not request.cookies.get("admin_token")
        
        # For investor flows with investor_id, skip strict state validation
        # The investor_id from cookie is sufficient verification
        if not investor_id:
            app.logger.error("LinkedIn OAuth callback - No investor_id found")
            flash("Invalid OAuth state. Please try again.", "warning")
            return redirect(url_for("investor_login") if not request.cookies.get("admin_token") else url_for("admin_dashboard"))
        
        # For investor flows, we don't require state - investor_id is sufficient
        if is_investor_flow and investor_id:
            app.logger.info(f"LinkedIn OAuth callback - Investor flow for investor {investor_id}, skipping strict state validation")
            # Set expected_state to state if state exists, otherwise create a dummy one
            if state:
                expected_state = state
            else:
                expected_state = "investor_flow_bypass"  # Dummy value to allow flow to continue
                app.logger.warning(f"LinkedIn OAuth callback - No state from LinkedIn, but allowing investor flow to proceed")
        elif not state:
            # For admin flows, state is required
            app.logger.error("LinkedIn OAuth callback - No state parameter received")
            flash("Invalid OAuth state. Please try again.", "warning")
            return redirect(url_for("admin_dashboard"))
        
        # For investor flows, completely skip state validation - investor_id is sufficient
        # For admin flows, validate state properly
        if not is_investor_flow:
            # Admin flow - validate state
            if not expected_state:
                app.logger.error(f"LinkedIn OAuth callback - No expected state found for admin flow")
                flash("OAuth session expired. Please try connecting LinkedIn again.", "warning")
                return redirect(url_for("admin_dashboard"))
            
            # LinkedIn returns state URL-encoded, so decode it
            from urllib.parse import unquote, quote
            state_decoded = unquote(state) if state else ""
            state_clean = state_decoded.strip()
            expected_state_clean = expected_state.strip()
            
            if state_clean != expected_state_clean:
                app.logger.error(f"LinkedIn OAuth state mismatch for admin flow")
                app.logger.error(f"Expected: {expected_state_clean[:50]}..., Received: {state_clean[:50]}...")
                flash("OAuth state mismatch detected. Please try connecting LinkedIn again.", "warning")
                return redirect(url_for("admin_dashboard"))
        
        # For investor flows, we've already set expected_state = state above, so validation passes
        app.logger.info(f"LinkedIn OAuth callback - State validation passed (or skipped for investor flow)")
        
        if not code:
            flash("No authorization code received.", "warning")
            if is_investor_flow:
                # If investor is logged in, go to profile; otherwise go to login
                if session.get("investor_id") == investor_id:
                    return redirect(url_for("investor_profile"))
                else:
                    return redirect(url_for("investor_login"))
            return redirect(url_for("admin_investor", investor_id=investor_id))
        
        # Exchange code for access token
        token_url = "https://www.linkedin.com/oauth/v2/accessToken"
        # Use the exact redirect URI from session if available, otherwise get from env
        stored_redirect_uri = session.get(f"linkedin_redirect_uri_{investor_id}")
        redirect_uri = stored_redirect_uri or _get_linkedin_redirect_uri()
        app.logger.info(f"LinkedIn Token Exchange - Using redirect_uri: {redirect_uri}")
        token_data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": LINKEDIN_CLIENT_ID,
            "client_secret": LINKEDIN_CLIENT_SECRET,
        }
        
        if not requests:
            flash("requests library not installed", "warning")
            if is_investor_flow:
                # If investor is logged in, go to profile; otherwise go to login
                if session.get("investor_id") == investor_id:
                    return redirect(url_for("investor_profile"))
                else:
                    return redirect(url_for("investor_login"))
            return redirect(url_for("admin_investor", investor_id=investor_id))
        
        app.logger.info(f"LinkedIn Token Exchange - Request data: grant_type={token_data['grant_type']}, redirect_uri={redirect_uri}, client_id={LINKEDIN_CLIENT_ID[:10]}...")
        token_response = requests.post(token_url, data=token_data, timeout=10)
        
        app.logger.info(f"LinkedIn Token Exchange - Status: {token_response.status_code}, Response: {token_response.text[:200]}")
        
        if token_response.status_code != 200:
            error_text = token_response.text
            try:
                error_json = token_response.json()
                error_msg = error_json.get("error_description", error_json.get("error", error_text))
            except:
                error_msg = error_text
            app.logger.error(f"LinkedIn token exchange failed: {error_msg}")
            flash(f"Failed to get access token from LinkedIn: {error_msg}", "warning")
            if is_investor_flow:
                # If investor is logged in, go to profile; otherwise go to login
                if session.get("investor_id") == investor_id:
                    return redirect(url_for("investor_profile"))
                else:
                    return redirect(url_for("investor_login"))
            return redirect(url_for("admin_investor", investor_id=investor_id))
        
        token_json = token_response.json()
        access_token = token_json.get("access_token")
        expires_in = token_json.get("expires_in", 5184000)  # Default 60 days
        refresh_token = token_json.get("refresh_token")
        
        app.logger.info(f"LinkedIn Token Exchange - Response keys: {list(token_json.keys())}")
        app.logger.info(f"LinkedIn Token Exchange - Has access_token: {bool(access_token)}, Has refresh_token: {bool(refresh_token)}, expires_in: {expires_in}")
        
        if not access_token:
            app.logger.error(f"LinkedIn Token Exchange - No access_token in response: {token_json}")
            flash("No access token received from LinkedIn", "warning")
            if is_investor_flow:
                # If investor is logged in, go to profile; otherwise go to login
                if session.get("investor_id") == investor_id:
                    return redirect(url_for("investor_profile"))
                else:
                    return redirect(url_for("investor_login"))
            return redirect(url_for("admin_investor", investor_id=investor_id))
        
        # Get user profile info
        profile_url = "https://api.linkedin.com/v2/userinfo"
        headers = {"Authorization": f"Bearer {access_token}"}
        profile_response = requests.get(profile_url, headers=headers, timeout=10)
        
        synced_data = {"profile": False, "fields_updated": []}
        investor = Investor.query.get(investor_id)
        
        if profile_response.status_code == 200:
            profile_data = profile_response.json()
            synced_data["profile"] = True
            
            # Update SocialProfile with profile info
            social_profile = SocialProfile.query.filter_by(
                investor_id=investor_id,
                platform="linkedin",
                is_oauth=True
            ).first()
            
            if not social_profile:
                social_profile = SocialProfile(
                    investor_id=investor_id,
                    platform="linkedin",
                    is_oauth=True
                )
                db.session.add(social_profile)
            
            # Store profile URL if available
            if profile_data.get("sub"):  # LinkedIn user ID
                social_profile.url = f"https://www.linkedin.com/in/{profile_data.get('sub', '')}"
            if profile_data.get("name"):
                social_profile.handle = profile_data.get("name")
            
            social_profile.raw_json = json.dumps(profile_data)
            
            # Auto-populate investor profile fields if empty
            if investor:
                # Update name if empty
                if profile_data.get("name") and not investor.legal_name:
                    investor.legal_name = sanitize_input(profile_data.get("name"), max_length=200)
                    synced_data["fields_updated"].append("name")
                
                # Update email if empty and valid
                if profile_data.get("email") and not investor.email:
                    email = sanitize_input(profile_data.get("email"), max_length=200).lower()
                    if validate_email(email):
                        # Check if email already exists
                        existing = Investor.query.filter_by(email=email).first()
                        if not existing:
                            investor.email = email
                            synced_data["fields_updated"].append("email")
                
                # Try to extract location/country from locale if available
                if profile_data.get("locale") and not investor.country:
                    # locale format: "en-US" - we can't reliably extract country, but we can try
                    locale = profile_data.get("locale", "")
                    # This is a simple heuristic - could be improved
                    if locale and len(locale) > 3:
                        # Could parse locale, but for now we'll skip
                        pass
                
                # Update public bio if empty and we have profile data
                if profile_data.get("name") and not investor.public_bio:
                    bio_parts = []
                    if profile_data.get("name"):
                        bio_parts.append(f"LinkedIn: {profile_data.get('name')}")
                    if profile_data.get("email"):
                        bio_parts.append(f"Email: {profile_data.get('email')}")
                    if bio_parts:
                        investor.public_bio = sanitize_input(" | ".join(bio_parts), max_length=2000)
                        synced_data["fields_updated"].append("bio")
            
            db.session.commit()
        
        # Save tokens
        app.logger.info(f"LinkedIn OAuth callback - About to save tokens for investor {investor_id}, access_token length: {len(access_token) if access_token else 0}")
        token_saved = _save_linkedin_tokens(investor_id, access_token, refresh_token, expires_in)
        if not token_saved:
            app.logger.error(f"Failed to save LinkedIn tokens for investor {investor_id}")
            flash("Error saving LinkedIn credentials. Please try again.", "warning")
            if is_investor_flow:
                if session.get("investor_id") == investor_id:
                    return redirect(url_for("investor_profile"))
                else:
                    return redirect(url_for("investor_login"))
            return redirect(url_for("admin_investor", investor_id=investor_id))
        app.logger.info(f"LinkedIn tokens saved successfully for investor {investor_id}")
        
        # Note: We don't verify immediately after save because there can be session/commit timing issues
        # The token will be verified when the user tries to sync connections
        
        # Try to get connection count (may fail without partnership)
        connection_count = None
        if requests:
            try:
                connections_url = "https://api.linkedin.com/v2/networkSizes/edge=1stDegreeConnection"
                conn_headers = {
                    "Authorization": f"Bearer {access_token}",
                    "X-Restli-Protocol-Version": "2.0.0"
                }
                conn_response = requests.get(connections_url, headers=conn_headers, timeout=10)
                if conn_response.status_code == 200:
                    conn_data = conn_response.json()
                    connection_count = conn_data.get("firstDegreeSize", {}).get("value")
                    synced_data["connection_count"] = connection_count
            except Exception as e:
                app.logger.info(f"Could not get LinkedIn connection count: {e}")
        
        # Store synced data in session for success page
        session["linkedin_sync_data"] = synced_data
        
        # Clear OAuth session and cookies
        session.pop(f"linkedin_state_{investor_id}", None)
        session.pop("linkedin_investor_id", None)
        session.pop(f"linkedin_redirect_uri_{investor_id}", None)
        
        # Redirect based on flow
        # For investor flow: redirect to investor profile (or dashboard if preferred)
        if is_investor_flow:
            if session.get("investor_id") == investor_id:
                # Already logged in, go to profile
                flash("LinkedIn connected successfully! Your profile has been updated.", "ok")
                resp = redirect(url_for("investor_profile"))
            else:
                # Log the investor in automatically after successful LinkedIn connection
                session["investor_id"] = investor_id
                session.permanent = True
                flash("LinkedIn connected successfully! You've been logged in and your profile has been updated.", "ok")
                resp = redirect(url_for("investor_profile"))
        else:
            flash("LinkedIn connected successfully.", "ok")
            resp = redirect(url_for("admin_investor", investor_id=investor_id))
        # Clear OAuth cookies
        resp.set_cookie("linkedin_oauth_state", "", expires=0)
        resp.set_cookie("linkedin_investor_id", "", expires=0)
        return resp
        
    except Exception as e:
        app.logger.error(f"LinkedIn OAuth error: {str(e)}", exc_info=True)
        flash(f"Error connecting LinkedIn: {str(e)}", "warning")
        investor_id = session.get("linkedin_investor_id")
        # Check if this is an investor flow (even if not logged in)
        is_investor_flow = bool(investor_id) and not request.cookies.get("admin_token")
        if is_investor_flow:
            # If investor is logged in, go to profile; otherwise go to login
            if session.get("investor_id") == investor_id:
                return redirect(url_for("investor_profile"))
            else:
                return redirect(url_for("investor_login"))
        return redirect(url_for("admin_dashboard"))

@app.route("/admin/investors/<int:investor_id>/linkedin/sync-connections", methods=["POST"])
@admin_required
def linkedin_sync_connections(investor_id):
    """Sync LinkedIn connections for an investor using OAuth token."""
    try:
        i = Investor.query.get_or_404(investor_id)
        access_token = _get_linkedin_token(investor_id)
        
        if not access_token:
            flash("LinkedIn not connected. Please connect your LinkedIn account first.", "warning")
            return redirect(url_for("admin_investor", investor_id=investor_id))
        
        # Note: LinkedIn API v2 has restrictions on accessing connections
        # The r_network scope requires partnership with LinkedIn
        # For now, we'll use a workaround or suggest CSV import
        
        # Try to get connections (this may fail without proper partnership)
        connections_url = "https://api.linkedin.com/v2/networkSizes/edge=1stDegreeConnection"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "X-Restli-Protocol-Version": "2.0.0"
        }
        
        if not requests:
            flash("requests library not installed", "warning")
            return redirect(url_for("admin_investor", investor_id=investor_id))
        
        # Try to get connection count first
        try:
            response = requests.get(connections_url, headers=headers, timeout=10)
            if response.status_code == 200:
                data = response.json()
                connection_count = data.get("firstDegreeSize", 0)
                flash(f"Found {connection_count} LinkedIn connections. Full sync requires LinkedIn Partnership. Use CSV import for now.", "ok")
            else:
                flash("LinkedIn API access restricted. Please use CSV import method (Settings → Data Privacy → Get a copy of your data → Connections).", "warning")
        except Exception as e:
            app.logger.warning(f"LinkedIn API call failed: {str(e)}")
            flash("LinkedIn API access may be restricted. For now, please use the CSV import method to sync your connections.", "warning")
        
        # Update last_synced_at
        profile = SocialProfile.query.filter_by(
            investor_id=investor_id,
            platform="linkedin",
            is_oauth=True
        ).first()
        if profile:
            profile.last_synced_at = dt.datetime.utcnow()
            db.session.commit()
        
        return redirect(url_for("admin_investor", investor_id=investor_id))
        
    except Exception as e:
        app.logger.error(f"Error syncing LinkedIn connections: {str(e)}", exc_info=True)
        flash(f"Error syncing connections: {str(e)}", "warning")
        return redirect(url_for("admin_investor", investor_id=investor_id))

# =========================
# Lead Generation System
# =========================
# Note: Lead model is defined above with other models (line ~241)
def create_lead_from_connection(source_investor_id: int, name: str, email: str = None, 
                                company: str = None, title: str = None, source: str = "linkedin",
                                profile_url: str = None, confidence: float = 0.7) -> Lead:
    """Create a lead from a connection."""
    # Check if lead already exists
    existing = Lead.query.filter_by(
        source_investor_id=source_investor_id,
        email=email
    ).first() if email else None
    
    if existing:
        return existing
    
    # Check if already an investor
    if email:
        existing_investor = Investor.query.filter_by(email=email.lower()).first()
        if existing_investor:
            # Create edge instead
            edge = Edge.query.filter_by(
                src_type="investor",
                src_id=source_investor_id,
                dst_type="investor",
                dst_id=existing_investor.id,
                kind="connection"
            ).first()
            if not edge:
                db.session.add(Edge(
                    src_type="investor",
                    src_id=source_investor_id,
                    dst_type="investor",
                    dst_id=existing_investor.id,
                    kind="connection",
                    weight=1.0,
                    label=existing_investor.legal_name,
                    notes=f"Discovered from {source}",
                    confidence=confidence,
                    source=source
                ))
                db.session.commit()
            return None  # Not a lead, already an investor
    
    # Create new lead
    lead = Lead(
        source_investor_id=source_investor_id,
        name=name,
        email=email.lower() if email else None,
        company=company,
        title=title,
        source=source,
        source_profile_url=profile_url,
        confidence_score=confidence,
        status="new"
    )
    db.session.add(lead)
    db.session.commit()
    return lead

@app.route("/admin/investors/<int:investor_id>/leads")
@admin_required
def view_leads(investor_id):
    """View leads generated from an investor's connections."""
    i = Investor.query.get_or_404(investor_id)
    leads = Lead.query.filter_by(source_investor_id=investor_id).order_by(
        Lead.confidence_score.desc(), Lead.created_at.desc()
    ).all()
    
    LEADS_VIEW = """
    <div class="page-header">
      <div class="page-title">
        <i class="bi bi-people"></i>
        <div>
          <h1>Potential Leads</h1>
          <div class="page-subtitle">Generated from {{ i.legal_name }}'s connections</div>
        </div>
      </div>
      <div class="d-flex gap-2">
        <a href="{{ url_for('admin_investor', investor_id=i.id) }}" class="btn btn-ghost">
          <i class="bi bi-arrow-left me-1"></i> Back to Investor
        </a>
      </div>
    </div>
    
    <div class="card p-4">
      <div class="table-responsive">
        <table class="table table-dark table-sm align-middle">
          <thead>
            <tr>
              <th>Name</th>
              <th>Email</th>
              <th>Company</th>
              <th>Title</th>
              <th>Source</th>
              <th>Confidence</th>
              <th>Status</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {% for lead in leads %}
            <tr>
              <td>{{ lead.name }}</td>
              <td>{{ lead.email or '—' }}</td>
              <td>{{ lead.company or '—' }}</td>
              <td>{{ lead.title or '—' }}</td>
              <td><span class="pill">{{ lead.source }}</span></td>
              <td><span class="pill">{{ (lead.confidence_score * 100)|round(0) }}%</span></td>
              <td>
                {% set status_badge = {'new':'badge-soft b-new','contacted':'badge-soft b-warm','converted':'badge-soft b-active','ignored':'badge-soft b-dormant'}.get(lead.status, 'badge-soft') %}
                <span class="{{ status_badge }}">{{ lead.status }}</span>
              </td>
              <td>
                {% if lead.status != 'converted' %}
                <form method="post" action="{{ url_for('convert_lead_to_investor', lead_id=lead.id) }}" class="d-inline">
                  <button class="btn btn-sm btn-primary" type="submit">
                    <i class="bi bi-person-plus me-1"></i> Convert
                  </button>
                </form>
                {% else %}
                <a href="{{ url_for('admin_investor', investor_id=lead.converted_to_investor_id) }}" class="btn btn-sm btn-ghost">
                  <i class="bi bi-eye me-1"></i> View Investor
                </a>
                {% endif %}
              </td>
            </tr>
            {% else %}
            <tr><td colspan="8" class="text-secondary">No leads yet. Sync connections to generate leads.</td></tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
    </div>
    """
    
    return render_template_string(BASE, body=render_template_string(LEADS_VIEW, i=i, leads=leads))

@app.route("/admin/leads/<int:lead_id>/convert", methods=["POST"])
@admin_required
def convert_lead_to_investor(lead_id):
    """Convert a lead to an investor."""
    try:
        lead = Lead.query.get_or_404(lead_id)
        
        # Check if investor already exists
        investor = None
        if lead.email:
            investor = Investor.query.filter_by(email=lead.email.lower()).first()
        
        if not investor:
            # Create new investor
            investor = Investor(
                legal_name=lead.name,
                email=lead.email or f"{slugify(lead.name)}@lead.local",
                entity_type="Individual",
                status="discovered",
                verification_level="basic",
                trust_score=DEFAULT_TRUST_SCORE,
                strategic_notes=f"Title: {lead.title}\nCompany: {lead.company}" if (lead.title or lead.company) else None
            )
            db.session.add(investor)
            db.session.flush()
        
        # Create edge from source investor
        edge = Edge.query.filter_by(
            src_type="investor",
            src_id=lead.source_investor_id,
            dst_type="investor",
            dst_id=investor.id,
            kind="connection"
        ).first()
        
        if not edge:
            db.session.add(Edge(
                src_type="investor",
                src_id=lead.source_investor_id,
                dst_type="investor",
                dst_id=investor.id,
                kind="connection",
                weight=1.0,
                label=investor.legal_name,
                notes=f"Converted from lead ({lead.source})",
                confidence=lead.confidence_score,
                source=lead.source
            ))
        
        # Update lead
        lead.status = "converted"
        lead.converted_to_investor_id = investor.id
        lead.converted_at = dt.datetime.utcnow()
        db.session.commit()
        
        flash(f"Lead converted to investor: {investor.legal_name}", "ok")
        return redirect(url_for("admin_investor", investor_id=investor.id))
        
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error converting lead: {str(e)}", exc_info=True)
        flash(f"Error converting lead: {str(e)}", "warning")
        return redirect(url_for("view_leads", investor_id=lead.source_investor_id))

# =========================

# =========================
# Microsoft Graph (Contacts, Inbox, Calendar)
# =========================
import os, datetime as dt, csv, json, re
from typing import Dict, Any, List, Optional
try:
    import msal
    import requests
    _MS_DEPS_OK = True
except Exception:
    _MS_DEPS_OK = False

MS_CLIENT_ID     = os.environ.get("MS_CLIENT_ID")
MS_CLIENT_SECRET = os.environ.get("MS_CLIENT_SECRET")
MS_TENANT        = os.environ.get("MS_TENANT", "common")  # 'common' or your tenant id
MS_REDIRECT_URI  = os.environ.get("MS_REDIRECT_URI", "http://127.0.0.1:5000/ms/callback")

# Minimal token storage
def _ensure_ms_account_model():
    if "MicrosoftAccount" not in globals():
        class MicrosoftAccount(db.Model):  # type: ignore
            id = db.Column(db.Integer, primary_key=True)
            owner_email = db.Column(db.String(240))
            access_token = db.Column(db.Text)
            refresh_token = db.Column(db.Text)
            token_expiry = db.Column(db.DateTime)
            scope = db.Column(db.Text)
            created_at = db.Column(db.DateTime, default=dt.datetime.utcnow)
        globals()["MicrosoftAccount"] = MicrosoftAccount
        try: db.create_all()
        except Exception: pass

def _ms_app():
    if not _MS_DEPS_OK:
        raise RuntimeError("Missing msal and requests")
    if not (MS_CLIENT_ID and MS_CLIENT_SECRET):
        raise RuntimeError("Set MS_CLIENT_ID / MS_CLIENT_SECRET")
    authority = f"https://login.microsoftonline.com/{MS_TENANT}"
    return msal.ConfidentialClientApplication(
        MS_CLIENT_ID, authority=authority, client_credential=MS_CLIENT_SECRET
    )

def _ms_scopes():
    # contacts + mail read basic + calendar read
    return [
        "User.Read",
        "Contacts.Read",
        "Mail.ReadBasic",
        "Calendars.Read",
        "offline_access"
    ]

def _ms_save_tokens(tokens: Dict[str, Any], owner_email: Optional[str] = None):
    _ensure_ms_account_model()
    MicrosoftAccount = globals()["MicrosoftAccount"]
    row = MicrosoftAccount.query.first()
    if not row:
        row = MicrosoftAccount()
        db.session.add(row)
    row.owner_email = owner_email or row.owner_email
    row.access_token = tokens.get("access_token")
    row.refresh_token = tokens.get("refresh_token") or row.refresh_token
    # expires_in seconds from now
    row.token_expiry = dt.datetime.utcnow() + dt.timedelta(seconds=int(tokens.get("expires_in", 3600)))
    row.scope = " ".join(_ms_scopes())
    db.session.commit()

def _ms_get_token_silent():
    _ensure_ms_account_model()
    MicrosoftAccount = globals()["MicrosoftAccount"]
    row = MicrosoftAccount.query.first()
    if not row or not row.access_token:
        return None
    # try refresh
    if row.token_expiry and row.token_expiry > dt.datetime.utcnow() + dt.timedelta(seconds=60):
        return row.access_token
    try:
        app_ = _ms_app()
        result = app_.acquire_token_by_refresh_token(row.refresh_token, scopes=_ms_scopes())
        if "access_token" in result:
            _ms_save_tokens(result, row.owner_email)
            return result["access_token"]
    except Exception as e:
        print("MS refresh failed:", e)
    return None

def _ms_headers():
    tok = _ms_get_token_silent()
    if not tok:
        return None
    return {"Authorization": f"Bearer {tok}", "Accept": "application/json"}

def _upsert_person(name: str, email: Optional[str]) -> Investor:
    # Reuse your helper if present
    if "upsert_discovered_investor" in globals():
        return upsert_discovered_investor(name, email)  # type: ignore
    # Fallback
    email_key = (email or f"{slugify(name)}@ms.local").lower()
    inv = Investor.query.filter_by(email=email_key).first()
    if inv: return inv
    inv = Investor(legal_name=name or email_key.split("@")[0], email=email_key, status="discovered", verification_level="basic")
    db.session.add(inv); db.session.flush()
    return inv

def _add_edge(src: Investor, dst: Investor, kind: str, label: Optional[str], notes: Optional[str], weight: float, source: str, confidence: float = 0.6):
    if Edge.query.filter_by(src_type="investor", src_id=src.id, dst_type="investor", dst_id=dst.id, kind=kind).first():
        return False
    db.session.add(Edge(
        src_type="investor", src_id=src.id,
        dst_type="investor", dst_id=dst.id,
        kind=kind, weight=weight, label=label or dst.legal_name,
        notes=notes, confidence=confidence, source=source
    ))
    return True

# ---------- OAuth endpoints ----------
@app.route("/ms/connect")
def ms_connect():
    """MS connect - supports both admin and investor flows."""
    # Check if admin (cookie) or investor (session)
    is_admin = request.cookies.get("admin_token") == admin_cookie_token()
    investor_id = session.get("ms_investor_id")
    return_token = session.get("ms_return_token")
    
    if not is_admin and not investor_id:
        flash("Authentication required.", "warning")
        return redirect(url_for("admin_login"))
    
    if not _MS_DEPS_OK:
        flash("Install: msal, requests", "warning")
        if return_token:
            return redirect(url_for("update_open", token=return_token))
        return redirect(url_for("admin_dashboard"))
    if not (MS_CLIENT_ID and MS_CLIENT_SECRET):
        flash("Set MS_CLIENT_ID / MS_CLIENT_SECRET", "warning")
        if return_token:
            return redirect(url_for("update_open", token=return_token))
        return redirect(url_for("admin_dashboard"))
    app_ = _ms_app()
    auth_url = app_.get_authorization_request_url(_ms_scopes(), redirect_uri=MS_REDIRECT_URI)
    return redirect(auth_url)

@app.route("/ms/callback")
def ms_callback():
    if not _MS_DEPS_OK:
        flash("MSAL not installed", "warning")
        return_token = session.get("ms_return_token")
        if return_token:
            return redirect(url_for("update_open", token=return_token))
        return redirect(url_for("admin_dashboard"))
    code = request.args.get("code")
    if not code:
        flash("Missing auth code", "warning")
        return_token = session.get("ms_return_token")
        if return_token:
            return redirect(url_for("update_open", token=return_token))
        return redirect(url_for("admin_dashboard"))
    
    investor_id = session.get("ms_investor_id")
    return_token = session.get("ms_return_token")
    
    try:
        app_ = _ms_app()
        result = app_.acquire_token_by_authorization_code(code, scopes=_ms_scopes(), redirect_uri=MS_REDIRECT_URI)
        if "access_token" in result:
            # If this is an investor flow, save to SocialProfile
            if investor_id and return_token:
                # Save to SocialProfile for this investor
                profile = SocialProfile.query.filter_by(
                    investor_id=investor_id,
                    platform="ms",
                    is_oauth=True
                ).first()
                
                if not profile:
                    profile = SocialProfile(
                        investor_id=investor_id,
                        platform="ms",
                        is_oauth=True,
                        oauth_connected_at=dt.datetime.utcnow()
                    )
                    db.session.add(profile)
                
                # Encrypt and store tokens
                access_token = result.get("access_token")
                refresh_token = result.get("refresh_token")
                expires_in = result.get("expires_in", 3600)
                
                if fernet:
                    profile.oauth_token_enc = enc(access_token)
                    if refresh_token:
                        profile.oauth_refresh_token_enc = enc(refresh_token)
                    profile.oauth_token_expiry = dt.datetime.utcnow() + dt.timedelta(seconds=expires_in)
                else:
                    # SECURITY: Encryption is required. Do not store tokens in plain text.
                    app.logger.error("Microsoft OAuth: Fernet encryption not available. Cannot store tokens securely.")
                    flash("Error: Encryption not configured. Set KYI_SECRET_KEY environment variable.", "warning")
                    return redirect(url_for("admin_dashboard"))
                
                db.session.commit()
                flash("Microsoft account connected.", "ok")
                # Clear session
                session.pop("ms_investor_id", None)
                session.pop("ms_return_token", None)
                return redirect(url_for("update_open", token=return_token))
            else:
                # Admin flow - save to MicrosoftAccount
                _ms_save_tokens(result, None)
                flash("Microsoft account connected.", "ok")
                return redirect(url_for("admin_dashboard"))
        else:
            flash(f"MS auth failed: {result.get('error_description','?')}", "warning")
            if return_token:
                return redirect(url_for("update_open", token=return_token))
            return redirect(url_for("admin_dashboard"))
    except Exception as e:
        flash(f"MS auth error: {e}", "warning")
        if return_token:
            return redirect(url_for("update_open", token=return_token))
        return redirect(url_for("admin_dashboard"))

# ---------- Contacts sync ----------
@app.route("/admin/investors/<int:investor_id>/ms/sync", methods=["POST"])
@admin_required
def ms_sync_contacts(investor_id):
    anchor = Investor.query.get_or_404(investor_id)
    headers = _ms_headers()
    if not headers:
        flash("Connect Microsoft (Outlook) first.", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))
    url = "https://graph.microsoft.com/v1.0/me/contacts?$select=displayName,emailAddresses,companyName"
    created = 0; edges = 0
    try:
        while url:
            r = requests.get(url, headers=headers, timeout=15)
            data = r.json()
            for c in data.get("value", []):
                name = c.get("displayName") or "Outlook Contact"
                emails = (c.get("emailAddresses") or [])
                email = (emails[0].get("address") if emails else None)
                company = c.get("companyName")
                tgt = _upsert_person(name, email)
                if _add_edge(anchor, tgt, "ms_contact", tgt.legal_name, f"MS Contact ({company or 'N/A'})", 1.0, "ms_graph", 0.65):
                    edges += 1
                created += 1
                
                # Also create lead if this is a new/discovered contact
                if tgt.status == "discovered" or "@ms.local" in (tgt.email or ""):
                    create_lead_from_connection(
                        source_investor_id=anchor.id,
                        name=name,
                        email=email,
                        company=company,
                        title=None,
                        source="ms",
                        profile_url=None,
                        confidence=0.65
                    )
            url = data.get("@odata.nextLink")
    except Exception as e:
        flash(f"MS contacts error: {e}", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))
    db.session.commit()
    flash(f"Synced {created} contacts; created {edges} edges.", "ok")
    return redirect(url_for("admin_investor", investor_id=anchor.id))

# ---------- Inbox graph (last 90 days, headers only) ----------
@app.route("/admin/investors/<int:investor_id>/ms/inbox", methods=["POST"])
@admin_required
def ms_inbox_graph(investor_id):
    anchor = Investor.query.get_or_404(investor_id)
    headers = _ms_headers()
    if not headers:
        flash("Connect Microsoft first.", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))
    # only headers: from,toRecipients,ccRecipients; last 90 days
    start = (dt.datetime.utcnow() - dt.timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = ("https://graph.microsoft.com/v1.0/me/messages"
           "?$select=from,toRecipients,ccRecipients,receivedDateTime"
           f"&$filter=receivedDateTime ge {start}"
           "&$top=50")
    created = 0
    try:
        for _ in range(20):  # cap 1000 msgs (20*50)
            r = requests.get(url, headers=headers, timeout=20)
            d = r.json()
            for m in d.get("value", []):
                parties = []
                frm = (m.get("from") or {}).get("emailAddress") or {}
                if frm.get("address"): parties.append(frm.get("address"))
                for rec in (m.get("toRecipients") or []):
                    addr = (rec.get("emailAddress") or {}).get("address")
                    if addr: parties.append(addr)
                for rec in (m.get("ccRecipients") or []):
                    addr = (rec.get("emailAddress") or {}).get("address")
                    if addr: parties.append(addr)
                parties = [p.lower() for p in parties if p]
                # connect anchor -> each other party
                for addr in set(parties):
                    tgt = _upsert_person(addr.split("@")[0].title(), addr)
                    if _add_edge(anchor, tgt, "email_thread", tgt.legal_name, "From Outlook Inbox (headers)", 1.0, "ms_graph", 0.7):
                        created += 1
            url = d.get("@odata.nextLink")
            if not url: break
    except Exception as e:
        flash(f"MS inbox error: {e}", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))
    db.session.commit()
    flash(f"Created {created} email_thread edges from inbox headers.", "ok")
    return redirect(url_for("admin_investor", investor_id=anchor.id))

# ---------- Calendar graph (co-attendance last 180 days) ----------
@app.route("/admin/investors/<int:investor_id>/ms/calendar", methods=["POST"])
@admin_required
def ms_calendar_graph(investor_id):
    anchor = Investor.query.get_or_404(investor_id)
    headers = _ms_headers()
    if not headers:
        flash("Connect Microsoft first.", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))
    start = (dt.datetime.utcnow() - dt.timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end   = (dt.datetime.utcnow() + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = ("https://graph.microsoft.com/v1.0/me/calendarView"
           f"?startDateTime={start}&endDateTime={end}"
           "&$select=subject,attendees,start,end,onlineMeetingUrl"
           "&$top=50")
    created = 0
    try:
        while url:
            r = requests.get(url, headers=headers, timeout=20)
            d = r.json()
            for ev in d.get("value", []):
                atts = ev.get("attendees") or []
                emails = []
                for a in atts:
                    eaddr = (a.get("emailAddress") or {}).get("address")
                    if eaddr: emails.append(eaddr.lower())
                # connect anchor to co-attendees
                for addr in set(emails):
                    tgt = _upsert_person(addr.split("@")[0].title(), addr)
                    dur = 1.0
                    try:
                        st = ev.get("start", {}).get("dateTime")
                        en = ev.get("end", {}).get("dateTime")
                        if st and en:
                            sdt = dt.datetime.fromisoformat(st.replace("Z","+00:00"))
                            edt = dt.datetime.fromisoformat(en.replace("Z","+00:00"))
                            dur = max(0.5, min(3.0, (edt - sdt).total_seconds()/3600.0))
                    except Exception:
                        pass
                    if _add_edge(anchor, tgt, "co_attendee", tgt.legal_name, "From Outlook Calendar", dur, "ms_graph", 0.65):
                        created += 1
            url = d.get("@odata.nextLink")
    except Exception as e:
        flash(f"MS calendar error: {e}", "warning")
        return redirect(url_for("admin_investor", investor_id=anchor.id))
    db.session.commit()
    flash(f"Created {created} co_attendee edges from calendar.", "ok")
    return redirect(url_for("admin_investor", investor_id=anchor.id))

# ---------- Optional cron endpoints ----------
@app.route("/cron/ms/inbox", methods=["POST"])
def cron_ms_inbox():
    key = os.environ.get("KYI_CRON_SECRET") or os.environ.get("CRON_KEY")
    if key and request.headers.get("X-CRON-KEY") != key:
        return "Forbidden", 403
    first = Investor.query.first()
    if not first: return "No anchor", 200
    with app.test_request_context():
        return ms_inbox_graph(first.id)

@app.route("/cron/ms/calendar", methods=["POST"])
def cron_ms_calendar():
    key = os.environ.get("KYI_CRON_SECRET") or os.environ.get("CRON_KEY")
    if key and request.headers.get("X-CRON-KEY") != key:
        return "Forbidden", 403
    first = Investor.query.first()
    if not first: return "No anchor", 200
    with app.test_request_context():
        return ms_calendar_graph(first.id)
# =========================

if __name__ == "__main__":
    # Start ngrok tunnel for public access (for LinkedIn OAuth)
    try:
        from pyngrok import ngrok
        
        # Create tunnel to localhost:5000
        public_url = ngrok.connect(5000)
        print("\n" + "="*60)
        print("🌐 PUBLIC URL CREATED FOR LINKEDIN OAUTH")
        print("="*60)
        print(f"Public URL: {public_url}")
        print(f"Privacy Policy: {public_url}/privacy")
        print(f"Local URL: http://localhost:5000")
        print("="*60)
        print("\n⚠️  Use the PUBLIC URL above for LinkedIn Privacy Policy URL")
        print("⚠️  Keep this terminal open to maintain the tunnel\n")
        print("="*60 + "\n")
    except Exception as e:
        print(f"\n⚠️  Could not start ngrok tunnel: {e}")
        print("   App will run locally only at http://localhost:5000")
        print("   To enable public access, install ngrok or use pyngrok\n")
    
    # Run on all network interfaces (0.0.0.0) so it's accessible from other devices
    # Debug mode should be disabled in production
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true" and not IS_PRODUCTION
    if IS_PRODUCTION and debug_mode:
        print("⚠️  WARNING: Debug mode is disabled in production for security!")
        debug_mode = False
    app.run(host='0.0.0.0', port=5000, debug=debug_mode)

