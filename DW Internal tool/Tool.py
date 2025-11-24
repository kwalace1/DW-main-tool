from flask import Flask, render_template, request, redirect, url_for, session, flash
from jinja2 import DictLoader
import os
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from functools import wraps
import datetime as dt
from werkzeug.security import generate_password_hash, check_password_hash
from flask_sqlalchemy import SQLAlchemy

# Load environment variables from .env file if it exists
try:
    from dotenv import load_dotenv
    load_dotenv()
    print("✓ Loaded environment variables from .env file")
except ImportError:
    pass  # python-dotenv not installed, skip .env loading

app = Flask(__name__)
app.secret_key = os.environ.get("DWGC_HUB_SECRET", "change-this-secret-key")

# Database setup for team user management
db_path = os.path.join(os.path.dirname(__file__), "instance", "hub_users.db")
app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
db = SQLAlchemy(app)

# Allowed email domains for team members
ALLOWED_EMAIL_DOMAINS = [
    "dwgrowthcapital.com",
    "dwgc.com",
    "dwgrowth.com",
    "dwgrowth.onmicrosoft.com"
]

# User model for team members
class TeamUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(200), unique=True, nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(50), default="member")  # member, admin
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=dt.datetime.utcnow)
    last_login = db.Column(db.DateTime)
    
    def set_password(self, password):
        """Hash and set password"""
        self.password_hash = generate_password_hash(password)
    
    def check_password(self, password):
        """Check password against hash"""
        return check_password_hash(self.password_hash, password)

# Initialize database
with app.app_context():
    db.create_all()
    
    # Create default admin user if it doesn't exist
    default_admin = TeamUser.query.filter_by(email="partner@dwgrowthcapital.com").first()
    if not default_admin:
        admin = TeamUser(
            email="partner@dwgrowthcapital.com",
            name="Admin User",
            role="admin",
            is_active=True
        )
        admin.set_password("dwgc-demo-pass")
        db.session.add(admin)
        db.session.commit()
        print("Created default admin user: partner@dwgrowthcapital.com")

# -------------------------------------------------------------------
# MICROSOFT 365 AUTHENTICATION SETUP
# -------------------------------------------------------------------
try:
    import msal
    import requests
    MSAL_AVAILABLE = True
except ImportError:
    MSAL_AVAILABLE = False
    msal = None
    requests = None

# Microsoft 365 OAuth Configuration
MS_CLIENT_ID = os.environ.get("MS_CLIENT_ID")
MS_CLIENT_SECRET = os.environ.get("MS_CLIENT_SECRET")
MS_TENANT = os.environ.get("MS_TENANT", "common")  # 'common' for multi-tenant, or your tenant ID
# Get redirect URI from environment
# For local: http://localhost:5000/auth/microsoft/callback
# For network: http://10.0.0.48:5000/auth/microsoft/callback  
# For Vercel: https://your-app.vercel.app/auth/microsoft/callback
MS_REDIRECT_URI = os.environ.get("MS_REDIRECT_URI", "http://localhost:5000/auth/microsoft/callback")

# Microsoft Graph API scopes - Optimized for Microsoft Business Basic tier
# Note: Some advanced scopes may require higher tier subscriptions
MS_SCOPES = [
    "User.Read",                    # Basic - Read user profile
    "Calendars.Read",               # Basic - Read calendars
    "Calendars.ReadWrite",          # Basic - Read/write calendars
    "Mail.Read",                    # Basic - Read mail
    "Mail.ReadWrite",               # Basic - Read/write mail
    "Mail.Send",                    # Basic - Send mail
    "Contacts.Read",                # Basic - Read contacts
    "Contacts.ReadWrite",           # Basic - Read/write contacts
    "Files.Read",                   # Basic - Read OneDrive files
    "Files.ReadWrite",              # Basic - Read/write OneDrive files
    "Files.Read.All",               # May require higher tier
    "Sites.Read.All",                # Basic - Read SharePoint sites
    "Sites.ReadWrite.All",          # Basic - Read/write SharePoint
    "Tasks.Read",                   # Basic - Read tasks (To-Do)
    "Tasks.ReadWrite",              # Basic - Read/write tasks
    "Team.ReadBasic.All",           # Basic - Read Teams info
    "Channel.ReadBasic.All",        # Basic - Read Teams channels
    "offline_access"                # Required for refresh tokens
]

def get_msal_app():
    """Create MSAL ConfidentialClientApplication"""
    if not MSAL_AVAILABLE:
        return None
    if not (MS_CLIENT_ID and MS_CLIENT_SECRET):
        return None
    authority = f"https://login.microsoftonline.com/{MS_TENANT}"
    return msal.ConfidentialClientApplication(
        MS_CLIENT_ID,
        authority=authority,
        client_credential=MS_CLIENT_SECRET
    )

def get_user_info(access_token):
    """Get user information from Microsoft Graph"""
    if not requests or not access_token:
        return None
    try:
        headers = {"Authorization": f"Bearer {access_token}"}
        response = requests.get(
            "https://graph.microsoft.com/v1.0/me",
            headers=headers,
            timeout=10
        )
        if response.status_code == 200:
            return response.json()
    except Exception as e:
        print(f"Error getting user info: {e}")
    return None

def refresh_access_token(refresh_token):
    """Refresh Microsoft 365 access token"""
    if not MSAL_AVAILABLE or not refresh_token:
        return None
    try:
        msal_app = get_msal_app()
        if not msal_app:
            return None
        result = msal_app.acquire_token_by_refresh_token(
            refresh_token,
            scopes=MS_SCOPES
        )
        if "access_token" in result:
            return result
    except Exception as e:
        print(f"Error refreshing token: {e}")
    return None

def get_valid_access_token():
    """Get a valid access token, refreshing if necessary"""
    access_token = session.get("ms_access_token")
    if not access_token:
        return None
    
    # Check if token is expired
    token_expiry = session.get("ms_token_expiry")
    if token_expiry:
        if isinstance(token_expiry, str):
            token_expiry = dt.datetime.fromisoformat(token_expiry.replace('Z', '+00:00'))
        if dt.datetime.utcnow() >= token_expiry - dt.timedelta(minutes=5):
            # Token expired or expiring soon, refresh it
            refresh_token = session.get("ms_refresh_token")
            if refresh_token:
                result = refresh_access_token(refresh_token)
                if result and "access_token" in result:
                    session["ms_access_token"] = result["access_token"]
                    session["ms_refresh_token"] = result.get("refresh_token", refresh_token)
                    session["ms_token_expiry"] = dt.datetime.utcnow() + dt.timedelta(seconds=result.get("expires_in", 3600))
                    return result["access_token"]
                else:
                    return None
            else:
                return None
    
    return access_token

def make_graph_request(endpoint, method="GET", data=None):
    """Make a request to Microsoft Graph API"""
    access_token = get_valid_access_token()
    if not access_token or not requests:
        return None
    
    try:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }
        
        if method == "GET":
            response = requests.get(
                f"https://graph.microsoft.com/v1.0{endpoint}",
                headers=headers,
                timeout=15
            )
        elif method == "POST":
            response = requests.post(
                f"https://graph.microsoft.com/v1.0{endpoint}",
                headers=headers,
                json=data,
                timeout=15
            )
        elif method == "PATCH":
            response = requests.patch(
                f"https://graph.microsoft.com/v1.0{endpoint}",
                headers=headers,
                json=data,
                timeout=15
            )
        else:
            return None
        
        if response.status_code in [200, 201, 204]:
            return response.json() if response.content else {}
        elif response.status_code == 204:
            return {}
        else:
            print(f"Graph API error: {response.status_code} - {response.text}")
            return None
    except Exception as e:
        print(f"Error making Graph request: {e}")
        return None

# Microsoft 365 Service Helper Functions
def get_recent_emails(limit=10):
    """Get recent emails from Outlook"""
    result = make_graph_request(f"/me/messages?$top={limit}&$orderby=receivedDateTime desc&$select=subject,from,receivedDateTime,isRead,id")
    if result and "value" in result:
        return result["value"]
    return []

def get_calendar_events(days_ahead=7):
    """Get upcoming calendar events"""
    start_date = dt.datetime.utcnow().isoformat() + "Z"
    end_date = (dt.datetime.utcnow() + dt.timedelta(days=days_ahead)).isoformat() + "Z"
    result = make_graph_request(
        f"/me/calendarview?startDateTime={start_date}&endDateTime={end_date}&$orderby=start/dateTime&$select=subject,start,end,location,organizer,isAllDay"
    )
    if result and "value" in result:
        return result["value"]
    return []

def get_onedrive_files(limit=20):
    """Get recent OneDrive files"""
    result = make_graph_request(f"/me/drive/recent?$top={limit}")
    if result and "value" in result:
        return result["value"]
    return []

def get_sharepoint_sites(limit=10):
    """Get SharePoint sites"""
    result = make_graph_request(f"/me/sites?$top={limit}&$select=displayName,webUrl,description")
    if result and "value" in result:
        return result["value"]
    return []

def get_contacts(limit=20):
    """Get contacts"""
    result = make_graph_request(f"/me/contacts?$top={limit}&$orderby=displayName&$select=displayName,emailAddresses,companyName,phoneNumbers")
    if result and "value" in result:
        return result["value"]
    return []

def get_tasks(limit=20):
    """Get tasks from Microsoft To-Do"""
    result = make_graph_request(f"/me/todo/lists")
    if result and "value" in result:
        # Get tasks from the first list (or all lists)
        all_tasks = []
        for task_list in result["value"][:3]:  # Limit to first 3 lists
            list_id = task_list.get("id")
            tasks = make_graph_request(f"/me/todo/lists/{list_id}/tasks?$top={limit}&$filter=status ne 'completed'&$orderby=importance desc,createdDateTime desc")
            if tasks and "value" in tasks:
                all_tasks.extend(tasks["value"])
        return all_tasks[:limit]
    return []

def get_teams_info():
    """Get Teams information"""
    result = make_graph_request("/me/joinedTeams?$select=displayName,description,id")
    if result and "value" in result:
        return result["value"]
    return []

# -------------------------------------------------------------------
# INTEGRATE KYI APPLICATION
# -------------------------------------------------------------------
try:
    # Set encoding for Windows console compatibility
    import sys
    import io
    if sys.platform == 'win32':
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
    
    # Import KYI app
    kyi_path = os.path.join(os.path.dirname(__file__), "kyi")
    if kyi_path not in sys.path:
        sys.path.insert(0, kyi_path)
    
    from kyi_app import app as kyi_app
    
    KYI_AVAILABLE = True
    print("KYI application integrated at /kyi/")
except Exception as e:
    KYI_AVAILABLE = False
    print(f"Could not integrate KYI: {e}")
    kyi_app = None

# -------------------------------------------------------------------
# INTEGRATE OUTREACH APPLICATION
# -------------------------------------------------------------------
try:
    # Import Outreach app
    outreach_path = os.path.join(os.path.dirname(__file__), "outreach")
    if outreach_path not in sys.path:
        sys.path.insert(0, outreach_path)
    
    from outreach_app import app as outreach_app
    
    OUTREACH_AVAILABLE = True
    print("Outreach application integrated at /outreach/")
except Exception as e:
    OUTREACH_AVAILABLE = False
    print(f"Could not integrate Outreach: {e}")
    outreach_app = None

# -------------------------------------------------------------------
# INTEGRATE ORBIT APPLICATION
# -------------------------------------------------------------------
try:
    # Import Orbit app
    orbit_path = os.path.join(os.path.dirname(__file__), "orbit")
    if orbit_path not in sys.path:
        sys.path.insert(0, orbit_path)
    
    from orbit_app import app as orbit_app
    
    ORBIT_AVAILABLE = True
    print("Orbit application integrated at /orbit/")
except Exception as e:
    ORBIT_AVAILABLE = False
    print(f"Could not integrate Orbit: {e}")
    orbit_app = None

# Mount all integrated apps using DispatcherMiddleware
# Build the dispatcher map with all available apps
dispatcher_map = {}
if KYI_AVAILABLE and kyi_app:
    dispatcher_map['/kyi'] = kyi_app.wsgi_app
if OUTREACH_AVAILABLE and outreach_app:
    dispatcher_map['/outreach'] = outreach_app.wsgi_app
if ORBIT_AVAILABLE and orbit_app:
    dispatcher_map['/orbit'] = orbit_app.wsgi_app

# Apply dispatcher if we have any apps to mount
if dispatcher_map:
    original_wsgi = app.wsgi_app
    app.wsgi_app = DispatcherMiddleware(original_wsgi, dispatcher_map)

# -------------------------------------------------------------------
# CONFIG: UPDATE THESE URLS TO POINT TO YOUR REAL TOOLS
# -------------------------------------------------------------------
DWGC_TOOL_URLS = {
    "kyi": "/kyi",          # Know Your Investor - integrated
    "outreach": "/outreach",  # Outreach System - integrated
    "orbit": "/orbit",      # Pricing Orbit - integrated
    "katana": "https://zenith-iota.vercel.app/",  # Katana System - external
}

# -------------------------------------------------------------------
# JINJA TEMPLATES (INLINE)
# -------------------------------------------------------------------
base_html = """
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <title>DW Growth & Capital Hub</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">

    <style>
        :root {
            /* Core DWGC palette (sampled from your image) */
            --dw-deep-green: #122c21;
            --dw-deep-green-alt: #1c362b;
            --dw-muted-teal: #4d645a;
            --dw-warm-beige: #beab9a;
            --dw-bg-gradient: linear-gradient(135deg, #4d645a, #beab9a);

            --dw-text-main: #111111;
            --dw-text-soft: #444444;
            --dw-surface: #f6f3ef;
            --dw-border-subtle: rgba(0,0,0,0.06);

            --radius-card: 14px;
            --radius-pill: 999px;

            --shadow-soft: 0 18px 40px rgba(0, 0, 0, 0.20);
            --shadow-subtle: 0 10px 25px rgba(0, 0, 0, 0.08);

            --font-serif: "Georgia", "Times New Roman", serif;
            --font-sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        }

        * {
            box-sizing: border-box;
        }

        html, body {
            margin: 0;
            padding: 0;
            height: 100%;
        }

        body {
            font-family: var(--font-sans);
            color: var(--dw-text-main);
            background: var(--dw-bg-gradient);
            -webkit-font-smoothing: antialiased;
        }

        a {
            color: inherit;
            text-decoration: none;
        }

        .app-shell {
            min-height: 100vh;
            display: flex;
            flex-direction: column;
        }

        /* Top Bar – only on authenticated pages */
        .top-bar {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 14px 32px;
            backdrop-filter: blur(18px);
            background: linear-gradient(
                to bottom,
                rgba(18, 44, 33, 0.93),
                rgba(18, 44, 33, 0.86)
            );
            border-bottom: 1px solid rgba(255, 255, 255, 0.06);
            color: #f8f5f0;
            position: sticky;
            top: 0;
            z-index: 20;
        }

        .top-bar-left {
            display: flex;
            align-items: baseline;
            gap: 10px;
        }

        .top-bar-logo-main {
            font-family: var(--font-serif);
            font-size: 24px;
            letter-spacing: 0.14em;
        }

        .top-bar-logo-sub {
            font-size: 12px;
            text-transform: uppercase;
            opacity: 0.78;
            letter-spacing: 0.16em;
        }

        .top-bar-nav {
            display: flex;
            align-items: center;
            gap: 4px;
            flex: 1;
            justify-content: center;
        }

        .nav-link {
            padding: 8px 16px;
            border-radius: 8px;
            font-size: 13px;
            text-transform: uppercase;
            letter-spacing: 0.1em;
            text-decoration: none;
            color: rgba(248, 245, 240, 0.75);
            transition: all 0.2s ease;
            font-weight: 500;
        }

        .nav-link:hover {
            background: rgba(190, 171, 154, 0.15);
            color: #f8f5f0;
        }

        .nav-link.active {
            background: rgba(190, 171, 154, 0.25);
            color: #f8f5f0;
            font-weight: 600;
        }

        .top-bar-right {
            display: flex;
            align-items: center;
            gap: 16px;
            font-size: 13px;
        }

        .user-pill {
            padding: 7px 16px;
            border-radius: var(--radius-pill);
            background: rgba(190, 171, 154, 0.12);
            border: 1px solid rgba(255, 255, 255, 0.18);
            display: flex;
            align-items: center;
            gap: 8px;
        }

        .user-circle {
            width: 22px;
            height: 22px;
            border-radius: 999px;
            border: 1px solid rgba(255, 255, 255, 0.55);
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 11px;
        }

        .logout-link {
            padding: 6px 14px;
            border-radius: var(--radius-pill);
            border: 1px solid rgba(248, 245, 240, 0.72);
            font-size: 12px;
            text-transform: uppercase;
            letter-spacing: 0.12em;
        }

        .logout-link:hover {
            background: rgba(248,245,240,0.16);
        }

        /* Main content wrapper */
        .content {
            flex: 1;
            display: flex;
            justify-content: center;
            padding: 32px 16px 40px;
        }

        .content-inner {
            width: 100%;
            max-width: 1080px;
        }

        /* Login Layout */
        .auth-body {
            display: flex;
            align-items: center;
            justify-content: center;
            min-height: 100vh;
        }

        .auth-card {
            width: 100%;
            max-width: 420px;
            background: radial-gradient(circle at top left, rgba(255,255,255,0.12), transparent),
                        radial-gradient(circle at bottom right, rgba(0,0,0,0.14), transparent),
                        rgba(7, 15, 12, 0.94);
            border-radius: 18px;
            padding: 28px 26px 26px;
            box-shadow: var(--shadow-soft);
            color: #f8f5f0;
            border: 1px solid rgba(255, 255, 255, 0.08);
        }

        .auth-logo-main {
            font-family: var(--font-serif);
            font-size: 34px;
            letter-spacing: 0.18em;
            text-align: center;
        }

        .auth-logo-sub {
            font-size: 12px;
            text-transform: uppercase;
            letter-spacing: 0.2em;
            opacity: 0.86;
            text-align: center;
            margin-top: 4px;
        }

        .auth-tagline {
            font-size: 13px;
            text-align: center;
            margin-top: 12px;
            opacity: 0.88;
        }

        .auth-divider {
            margin: 18px 0 2px;
            height: 1px;
            background: linear-gradient(to right,
                                        rgba(248,245,240,0.02),
                                        rgba(248,245,240,0.5),
                                        rgba(248,245,240,0.02));
        }

        .auth-caption {
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.2em;
            color: rgba(248,245,240,0.7);
            margin-bottom: 10px;
        }

        .form-group {
            margin-bottom: 14px;
        }

        label {
            display: block;
            font-size: 12px;
            margin-bottom: 5px;
            letter-spacing: 0.06em;
            text-transform: uppercase;
            color: rgba(248,245,240,0.82);
        }

        input[type="email"],
        input[type="password"] {
            width: 100%;
            padding: 9px 10px;
            border-radius: 8px;
            border: 1px solid rgba(248,245,240,0.25);
            background: rgba(5, 10, 9, 0.8);
            color: #f8f5f0;
            font-size: 13px;
        }

        input::placeholder {
            color: rgba(248,245,240,0.45);
        }

        .btn-primary {
            width: 100%;
            margin-top: 6px;
            padding: 10px 14px;
            border-radius: 999px;
            border: none;
            background: linear-gradient(120deg, #beab9a, #8c7561);
            color: #111111;
            font-weight: 600;
            font-size: 13px;
            text-transform: uppercase;
            letter-spacing: 0.16em;
            cursor: pointer;
        }

        .btn-primary:hover {
            filter: brightness(1.04);
        }

        .auth-footnote {
            margin-top: 14px;
            font-size: 11px;
            text-align: center;
            color: rgba(248,245,240,0.65);
        }

        .flash-error {
            background: rgba(255, 90, 90, 0.1);
            border: 1px solid rgba(255, 90, 90, 0.4);
            color: #ffb3b3;
            padding: 8px 10px;
            border-radius: 8px;
            font-size: 12px;
            margin-bottom: 10px;
        }

        /* HUB DASHBOARD */

        .hero {
            background: rgba(246, 243, 239, 0.96);
            border-radius: 18px;
            box-shadow: var(--shadow-soft);
            padding: 22px 22px 20px;
            border: 1px solid var(--dw-border-subtle);
            display: grid;
            grid-template-columns: minmax(0, 2.3fr) minmax(0, 1.5fr);
            gap: 20px;
        }

        .hero-left-title {
            font-family: var(--font-serif);
            font-size: 30px;
            letter-spacing: 0.18em;
            text-transform: uppercase;
            color: var(--dw-deep-green);
        }

        .hero-left-sub {
            font-size: 13px;
            text-transform: uppercase;
            letter-spacing: 0.18em;
            color: var(--dw-muted-teal);
            margin-top: 6px;
        }

        .hero-tagline {
            margin-top: 14px;
            font-size: 14px;
            color: var(--dw-text-soft);
            max-width: 460px;
        }

        .hero-chips {
            margin-top: 16px;
            display: flex;
            flex-wrap: wrap;
            gap: 10px;
        }

        .hero-chip {
            padding: 7px 12px;
            border-radius: var(--radius-pill);
            border: 1px solid var(--dw-border-subtle);
            background: rgba(255,255,255,0.75);
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.14em;
            color: var(--dw-muted-teal);
        }

        .hero-right {
            border-radius: 16px;
            background: radial-gradient(circle at top left, rgba(77,100,90,0.18), transparent),
                        radial-gradient(circle at bottom right, rgba(190,171,154,0.5), transparent),
                        #e1d5c8;
            padding: 16px 16px 18px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }

        .hero-right-label {
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.16em;
            color: rgba(17,17,17,0.7);
            margin-bottom: 6px;
        }

        .hero-metric-main {
            font-size: 26px;
            font-weight: 600;
            color: #111111;
        }

        .hero-metric-sub {
            font-size: 12px;
            color: rgba(17,17,17,0.7);
            margin-top: 3px;
        }

        .hero-footnote {
            font-size: 11px;
            margin-top: 16px;
            color: rgba(17,17,17,0.7);
        }

        .cards-grid {
            margin-top: 24px;
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
            gap: 18px;
        }

        /* Workflow Section */
        .workflow-section {
            margin-top: 40px;
            background: rgba(246, 243, 239, 0.96);
            border-radius: 18px;
            box-shadow: var(--shadow-soft);
            padding: 28px;
            border: 1px solid var(--dw-border-subtle);
        }

        .workflow-header {
            margin-bottom: 24px;
        }

        .workflow-title {
            font-family: var(--font-serif);
            font-size: 22px;
            color: var(--dw-deep-green);
            margin-bottom: 6px;
            letter-spacing: 0.1em;
        }

        .workflow-subtitle {
            font-size: 13px;
            color: var(--dw-text-soft);
            text-transform: uppercase;
            letter-spacing: 0.08em;
        }

        .workflow-steps {
            display: flex;
            align-items: center;
            justify-content: space-between;
            flex-wrap: wrap;
            gap: 12px;
        }

        .workflow-step {
            flex: 1;
            min-width: 180px;
            display: flex;
            align-items: center;
            gap: 12px;
            padding: 16px;
            background: rgba(255, 255, 255, 0.8);
            border-radius: 12px;
            border: 1px solid var(--dw-border-subtle);
        }

        .workflow-step-primary {
            background: linear-gradient(135deg, rgba(190, 171, 154, 0.15), rgba(77, 100, 90, 0.1));
            border-color: var(--dw-warm-beige);
        }

        .workflow-step-number {
            width: 36px;
            height: 36px;
            border-radius: 50%;
            background: linear-gradient(135deg, var(--dw-deep-green), var(--dw-deep-green-alt));
            color: #f8f5f0;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 700;
            font-size: 16px;
            flex-shrink: 0;
        }

        .workflow-step-primary .workflow-step-number {
            background: linear-gradient(135deg, var(--dw-warm-beige), var(--dw-muted-teal));
            color: #111111;
        }

        .workflow-step-content {
            flex: 1;
        }

        .workflow-step-title {
            font-weight: 600;
            color: var(--dw-deep-green);
            font-size: 14px;
            margin-bottom: 4px;
        }

        .workflow-step-desc {
            font-size: 12px;
            color: var(--dw-text-soft);
            line-height: 1.5;
        }

        .workflow-arrow {
            font-size: 20px;
            color: var(--dw-muted-teal);
            font-weight: 600;
            flex-shrink: 0;
        }

        /* Section Headers */
        .tools-section, .operations-section {
            margin-top: 40px;
        }

        .section-header-custom {
            margin-bottom: 20px;
        }

        .section-title-custom {
            font-family: var(--font-serif);
            font-size: 24px;
            color: var(--dw-deep-green);
            margin-bottom: 6px;
            letter-spacing: 0.1em;
        }

        .section-subtitle-custom {
            font-size: 13px;
            color: var(--dw-text-soft);
            text-transform: uppercase;
            letter-spacing: 0.08em;
        }

        .tool-card-primary {
            background: linear-gradient(135deg, rgba(246, 243, 239, 0.98), rgba(237, 232, 223, 0.95));
            border: 2px solid var(--dw-warm-beige);
            box-shadow: 0 12px 32px rgba(18, 44, 33, 0.15);
        }

        .tool-card {
            background: rgba(246,243,239,0.98);
            border-radius: 16px;
            border: 1px solid var(--dw-border-subtle);
            box-shadow: var(--shadow-subtle);
            padding: 16px 16px 14px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
        }

        .tool-pill {
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.18em;
            color: var(--dw-muted-teal);
            margin-bottom: 10px;
        }

        .tool-title {
            font-family: var(--font-serif);
            font-size: 18px;
            color: var(--dw-deep-green-alt);
            margin-bottom: 8px;
        }

        .tool-desc {
            font-size: 13px;
            color: var(--dw-text-soft);
            margin-bottom: 16px;
        }

        .tool-meta {
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.12em;
            color: rgba(0,0,0,0.55);
            margin-bottom: 12px;
        }

        .tool-footer {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 8px;
        }

        .tool-button {
            padding: 8px 14px;
            border-radius: 999px;
            border: none;
            font-size: 12px;
            text-transform: uppercase;
            letter-spacing: 0.16em;
            cursor: pointer;
            background: linear-gradient(120deg, #122c21, #1c362b);
            color: #f8f5f0;
        }

        .tool-button:hover {
            filter: brightness(1.05);
        }

        .tool-footnote {
            font-size: 11px;
            color: rgba(0,0,0,0.55);
        }

        /* Microsoft 365 Integration Styles */
        .ms365-section {
            margin-top: 32px;
        }

        .ms365-section-title {
            font-family: var(--font-serif);
            font-size: 22px;
            color: var(--dw-deep-green);
            margin-bottom: 18px;
            letter-spacing: 0.12em;
        }

        .ms365-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
            gap: 18px;
            margin-top: 20px;
        }

        .ms365-widget {
            background: rgba(246,243,239,0.98);
            border-radius: 16px;
            border: 1px solid var(--dw-border-subtle);
            box-shadow: var(--shadow-subtle);
            padding: 18px;
        }

        .ms365-widget-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 14px;
        }

        .ms365-widget-title {
            font-size: 14px;
            font-weight: 600;
            color: var(--dw-deep-green-alt);
            text-transform: uppercase;
            letter-spacing: 0.1em;
        }

        .ms365-widget-link {
            font-size: 11px;
            color: var(--dw-muted-teal);
            text-transform: uppercase;
            letter-spacing: 0.1em;
            text-decoration: none;
        }

        .ms365-widget-link:hover {
            text-decoration: underline;
        }

        .ms365-item {
            padding: 10px 0;
            border-bottom: 1px solid var(--dw-border-subtle);
        }

        .ms365-item:last-child {
            border-bottom: none;
        }

        .ms365-item-title {
            font-size: 13px;
            color: var(--dw-text-main);
            font-weight: 500;
            margin-bottom: 4px;
        }

        .ms365-item-meta {
            font-size: 11px;
            color: var(--dw-text-soft);
            text-transform: uppercase;
            letter-spacing: 0.08em;
        }

        .ms365-empty {
            font-size: 12px;
            color: var(--dw-text-soft);
            font-style: italic;
            padding: 20px 0;
            text-align: center;
        }

        .ms365-connect-prompt {
            background: linear-gradient(135deg, rgba(77,100,90,0.1), rgba(190,171,154,0.1));
            border: 1px solid var(--dw-border-subtle);
            border-radius: 16px;
            padding: 24px;
            text-align: center;
        }

        .ms365-connect-prompt-title {
            font-size: 16px;
            color: var(--dw-deep-green);
            margin-bottom: 8px;
            font-weight: 600;
        }

        .ms365-connect-prompt-text {
            font-size: 13px;
            color: var(--dw-text-soft);
            margin-bottom: 16px;
        }

        .ms365-connect-button {
            display: inline-block;
            padding: 10px 20px;
            background: #0078d4;
            color: #ffffff;
            border-radius: 999px;
            text-decoration: none;
            font-size: 12px;
            text-transform: uppercase;
            letter-spacing: 0.12em;
            font-weight: 600;
        }

        .ms365-connect-button:hover {
            background: #106ebe;
        }

        @media (max-width: 900px) {
            .hero {
                grid-template-columns: minmax(0,1fr);
            }
        }

        @media (max-width: 780px) {
            .cards-grid {
                grid-template-columns: minmax(0,1fr);
            }

            .top-bar {
                padding-inline: 18px;
                flex-wrap: wrap;
            }

            .top-bar-nav {
                order: 3;
                width: 100%;
                justify-content: center;
                margin-top: 8px;
                padding-top: 8px;
                border-top: 1px solid rgba(255, 255, 255, 0.1);
            }

            .top-bar-logo-main {
                font-size: 20px;
            }

            .content {
                padding-inline: 12px;
            }

            .workflow-steps {
                flex-direction: column;
            }

            .workflow-arrow {
                transform: rotate(90deg);
                margin: 8px 0;
            }

            .workflow-step {
                width: 100%;
            }
        }

    </style>
</head>
<body class="{% block body_class %}{% endblock %}">
<div class="app-shell">
    {% if session.get('user_email') and not request.path.startswith('/login') %}
    <header class="top-bar">
        <div class="top-bar-left">
            <a href="/hub" style="text-decoration: none; color: inherit; display: flex; align-items: center; gap: 12px;">
                <div class="top-bar-logo-main">DW</div>
                <div class="top-bar-logo-sub">GROWTH &amp; CAPITAL HUB</div>
            </a>
        </div>
        <nav class="top-bar-nav">
            <a href="/hub" class="nav-link {% if request.path == '/hub' or request.path == '/' %}active{% endif %}">Hub</a>
            {% if kyi_available %}
            <a href="/kyi" class="nav-link {% if request.path.startswith('/kyi') %}active{% endif %}">KYI</a>
            {% endif %}
            {% if outreach_available %}
            <a href="/outreach" class="nav-link {% if request.path.startswith('/outreach') %}active{% endif %}">Outreach</a>
            {% endif %}
            {% if orbit_available %}
            <a href="/orbit" class="nav-link {% if request.path.startswith('/orbit') %}active{% endif %}">Orbit</a>
            {% endif %}
            <a href="https://zenith-iota.vercel.app/" class="nav-link" target="_blank" rel="noopener noreferrer">Katana</a>
        </nav>
        <div class="top-bar-right">
            <div class="user-pill">
                <div class="user-circle">
                    {{ (session.get('user_name', '') or session.get('user_email', ''))[:2].upper() }}
                </div>
                <div>
                    <div style="font-size:11px; opacity:0.8;">Signed in</div>
                    <div style="font-size:12px;">{{ session.get('user_name') or session.get('user_email') }}</div>
                    {% if session.get('ms_access_token') %}
                    <div style="font-size:10px; opacity:0.6; margin-top:2px;">Microsoft 365</div>
                    {% endif %}
                </div>
            </div>
            <a href="{{ url_for('logout') }}" class="logout-link">Logout</a>
        </div>
    </header>
    {% endif %}

    {% block main %}{% endblock %}
</div>
</body>
</html>
"""

login_html = """
{% extends "base.html" %}
{% block body_class %}auth-body{% endblock %}
{% block main %}
<div class="auth-card">
    <div class="auth-logo-main">DW</div>
    <div class="auth-logo-sub">GROWTH &amp; CAPITAL</div>
    <div class="auth-tagline">Operator first private equity tools hub.</div>

    <div class="auth-divider"></div>

    <div class="auth-caption">Secure sign-in</div>

    {% if error %}
    <div class="flash-error">{{ error }}</div>
    {% endif %}

    {% if ms_auth_enabled %}
    <div style="margin-bottom: 16px;">
        <a href="{{ url_for('auth_microsoft') }}" class="btn-ms365" style="display: block; text-align: center; padding: 10px 14px; border-radius: 999px; background: #0078d4; color: #ffffff; font-weight: 600; font-size: 13px; text-transform: uppercase; letter-spacing: 0.16em; text-decoration: none; border: none; cursor: pointer;">
            <span style="margin-right: 8px;">🔷</span> Sign in with Microsoft 365
        </a>
    </div>
    <div style="text-align: center; margin: 14px 0; color: rgba(248,245,240,0.6); font-size: 11px; text-transform: uppercase; letter-spacing: 0.1em;">OR</div>
    {% endif %}

    <form method="post">
        <div class="form-group">
            <label for="email">Work Email</label>
            <input type="email" id="email" name="email" placeholder="you@dwgrowthcapital.com" required>
        </div>
        <div class="form-group">
            <label for="password">Access Key</label>
            <input type="password" id="password" name="password" placeholder="Enter your password" required>
        </div>
        <button type="submit" class="btn-primary">Enter Hub</button>
    </form>

    <div class="auth-footnote">
        Internal use only. For DW Growth &amp; Capital partners, operators, and analysts.
    </div>
    <div style="margin-top: 16px; text-align: center;">
        <a href="{{ url_for('register') }}" style="color: rgba(248,245,240,0.8); font-size: 12px; text-decoration: underline;">Need an account? Register with your DWGC email</a>
    </div>
</div>
{% endblock %}
"""

register_html = """
{% extends "base.html" %}
{% block body_class %}auth-body{% endblock %}
{% block main %}
<div class="auth-card">
    <div class="auth-logo-main">DW</div>
    <div class="auth-logo-sub">GROWTH &amp; CAPITAL</div>
    <div class="auth-tagline">Create your team account.</div>

    <div class="auth-divider"></div>

    <div class="auth-caption">Team Registration</div>

    {% if error %}
    <div class="flash-error">{{ error }}</div>
    {% endif %}

    {% if success %}
    <div style="background: rgba(90, 255, 90, 0.1); border: 1px solid rgba(90, 255, 90, 0.4); color: #b3ffb3; padding: 8px 10px; border-radius: 8px; font-size: 12px; margin-bottom: 10px;">
        {{ success }}
    </div>
    {% endif %}

    <form method="post">
        <div class="form-group">
            <label for="name">Full Name</label>
            <input type="text" id="name" name="name" placeholder="John Doe" required>
        </div>
        <div class="form-group">
            <label for="email">DWGC Email</label>
            <input type="email" id="email" name="email" placeholder="you@dwgrowthcapital.com" required>
        </div>
        <div class="form-group">
            <label for="password">Access Key</label>
            <input type="password" id="password" name="password" placeholder="Minimum 8 characters" required minlength="8">
        </div>
        <div class="form-group">
            <label for="confirm_password">Confirm Access Key</label>
            <input type="password" id="confirm_password" name="confirm_password" placeholder="Re-enter your password" required minlength="8">
        </div>
        <button type="submit" class="btn-primary">Create Account</button>
    </form>

    <div class="auth-footnote">
        Registration is only available for @dwgrowthcapital.com email addresses.
    </div>
    <div style="margin-top: 16px; text-align: center;">
        <a href="{{ url_for('login') }}" style="color: rgba(248,245,240,0.8); font-size: 12px; text-decoration: underline;">Already have an account? Log in</a>
    </div>
</div>
{% endblock %}
"""

admin_users_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <div style="margin-bottom: 24px;">
            <a href="{{ url_for('hub') }}" style="color: var(--dw-muted-teal); text-decoration: none; font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em;">← Back to Hub</a>
            <h1 style="font-family: var(--font-serif); font-size: 28px; color: var(--dw-deep-green); margin-top: 12px;">Team Member Management</h1>
        </div>
        <div class="ms365-widget">
            <div class="ms365-widget-header">
                <div class="ms365-widget-title">Team Members</div>
            </div>
            {% if users %}
                {% for user in users %}
                <div class="ms365-item">
                    <div style="display: flex; justify-content: space-between; align-items: start;">
                        <div style="flex: 1;">
                            <div class="ms365-item-title">{{ user.name }} ({{ user.email }})</div>
                            <div class="ms365-item-meta">
                                Role: {{ user.role }} | 
                                Status: {% if user.is_active %}<span style="color: green;">Active</span>{% else %}<span style="color: red;">Inactive</span>{% endif %}<br>
                                Created: {{ user.created_at.strftime('%Y-%m-%d') if user.created_at else 'N/A' }} | 
                                Last Login: {{ user.last_login.strftime('%Y-%m-%d') if user.last_login else 'Never' }}
                            </div>
                        </div>
                        <div style="display: flex; gap: 8px; margin-left: 16px;">
                            {% if user.role == 'admin' and user.email != session.get('user_email') %}
                            <form method="post" action="{{ url_for('demote_user', user_id=user.id) }}" style="display: inline;">
                                <button type="submit" class="tool-button" style="padding: 6px 12px; font-size: 11px;">Demote</button>
                            </form>
                            {% elif user.role == 'member' %}
                            <form method="post" action="{{ url_for('promote_user', user_id=user.id) }}" style="display: inline;">
                                <button type="submit" class="tool-button" style="padding: 6px 12px; font-size: 11px;">Promote</button>
                            </form>
                            {% endif %}
                            {% if user.email != session.get('user_email') %}
                            <form method="post" action="{{ url_for('toggle_user', user_id=user.id) }}" style="display: inline;">
                                <button type="submit" class="tool-button" style="padding: 6px 12px; font-size: 11px; background: {% if user.is_active %}linear-gradient(120deg, #8c7561, #6b5a4a){% else %}linear-gradient(120deg, #4d645a, #3d5249){% endif %};">
                                    {% if user.is_active %}Deactivate{% else %}Activate{% endif %}
                                </button>
                            </form>
                            <form method="post" action="{{ url_for('delete_user', user_id=user.id) }}" style="display: inline;" onsubmit="return confirm('Are you sure you want to delete this user?');">
                                <button type="submit" class="tool-button" style="padding: 6px 12px; font-size: 11px; background: linear-gradient(120deg, #8b0000, #6b0000);">Delete</button>
                            </form>
                            {% endif %}
                        </div>
                    </div>
                </div>
                {% endfor %}
            {% else %}
                <div class="ms365-empty">No team members found</div>
            {% endif %}
        </div>
    </div>
</main>
{% endblock %}
"""

hub_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <section class="hero">
            <div>
                <div class="hero-left-title">DW</div>
                <div class="hero-left-sub">Growth &amp; Capital Hub</div>
                <div class="hero-tagline">
                    Your command center for deal flow: start with marketing &amp; sales tools (KYI, Outreach, Orbit)
                    for initial engagement, then move to Katana for ongoing business operations.
                </div>
                <div class="hero-chips">
                    <div class="hero-chip">Know Your Investor</div>
                    <div class="hero-chip">Outreach &amp; Deal Flow</div>
                    <div class="hero-chip">Pricing Orbit</div>
                    <div class="hero-chip">Katana System</div>
                </div>
            </div>
            <div class="hero-right">
                <div>
                    <div class="hero-right-label">Today’s focus</div>
                    <div class="hero-metric-main">
                        Consolidated tools. Operator-first execution.
                    </div>
                    <div class="hero-metric-sub">
                        <strong>Marketing &amp; Sales:</strong> Use KYI, Outreach, and Orbit for initial engagement.<br>
                        <strong>Operations:</strong> Use Katana for ongoing business management.
                    </div>
                </div>
                <div class="hero-footnote">
                    Tip: Set this hub as your browser start page during DWGC working blocks.
                </div>
            </div>
        </section>

        <!-- Workflow Section -->
        <section class="workflow-section">
            <div class="workflow-header">
                <div class="workflow-title">Typical Workflow</div>
                <div class="workflow-subtitle">From initial engagement to ongoing operations</div>
            </div>
            <div class="workflow-steps">
                <div class="workflow-step">
                    <div class="workflow-step-number">1</div>
                    <div class="workflow-step-content">
                        <div class="workflow-step-title">Identify &amp; Research</div>
                        <div class="workflow-step-desc">Use <strong>KYI</strong> to find investors, map networks, and score fit</div>
                    </div>
                </div>
                <div class="workflow-arrow">→</div>
                <div class="workflow-step">
                    <div class="workflow-step-number">2</div>
                    <div class="workflow-step-content">
                        <div class="workflow-step-title">Engage &amp; Outreach</div>
                        <div class="workflow-step-desc">Use <strong>Outreach</strong> to track calls, emails, and follow-ups</div>
                    </div>
                </div>
                <div class="workflow-arrow">→</div>
                <div class="workflow-step">
                    <div class="workflow-step-number">3</div>
                    <div class="workflow-step-content">
                        <div class="workflow-step-title">Structure &amp; Price</div>
                        <div class="workflow-step-desc">Use <strong>Orbit</strong> to design offers and model pricing</div>
                    </div>
                </div>
                <div class="workflow-arrow">→</div>
                <div class="workflow-step workflow-step-primary">
                    <div class="workflow-step-number">4</div>
                    <div class="workflow-step-content">
                        <div class="workflow-step-title">Operate &amp; Manage</div>
                        <div class="workflow-step-desc">Use <strong>Katana</strong> for ongoing business operations and KPIs</div>
                    </div>
                </div>
            </div>
        </section>

        <!-- Marketing & Sales Tools Section -->
        <section class="tools-section">
            <div class="section-header-custom">
                <div>
                    <div class="section-title-custom">Marketing &amp; Sales Tools</div>
                    <div class="section-subtitle-custom">Use these for initial engagement, outreach, and deal structuring</div>
                </div>
            </div>
            <div class="cards-grid">
                <!-- KYI -->
                <article class="tool-card">
                    <div>
                        <div class="tool-pill">Investor Intelligence</div>
                        <div class="tool-title">KYI – Know Your Investor</div>
                        <div class="tool-desc">
                            Deep investor profiles, network mapping, and recommendation logic to align
                            the right capital with the right operator at the right time.
                        </div>
                        <div class="tool-meta">
                            Use for · Capital mapping · Warm intros · Fit scoring
                        </div>
                    </div>
                    <div class="tool-footer">
                        <a class="tool-button" href="{{ urls.kyi }}">
                            Open KYI
                        </a>
                        <div class="tool-footnote">
                            Opens the integrated KYI system.
                        </div>
                    </div>
                </article>

                <!-- Outreach -->
                <article class="tool-card">
                    <div>
                        <div class="tool-pill">Market Coverage</div>
                        <div class="tool-title">Outreach System</div>
                        <div class="tool-desc">
                            Track touchpoints across the 6,700+ target businesses: calls, emails, stages,
                            and weekly performance against our coverage goals.
                        </div>
                        <div class="tool-meta">
                            Use for · Calling blocks · Follow-ups · Coverage tracking
                        </div>
                    </div>
                    <div class="tool-footer">
                        <a class="tool-button" href="{{ urls.outreach }}">
                            Open Outreach
                        </a>
                        <div class="tool-footnote">
                            Opens the integrated Outreach system.
                        </div>
                    </div>
                </article>

                <!-- Orbit -->
                <article class="tool-card">
                    <div>
                        <div class="tool-pill">Structure &amp; Pricing</div>
                        <div class="tool-title">DWGC Pricing Orbit</div>
                        <div class="tool-desc">
                            Visual orbit for configuring Katana + DWGC packages, modeling pricing, and
                            saving structures that match each operator's needs.
                        </div>
                        <div class="tool-meta">
                            Use for · Offer design · Scenario planning · Deal proposals
                        </div>
                    </div>
                    <div class="tool-footer">
                        <a class="tool-button" href="{{ urls.orbit }}">
                            Open Orbit
                        </a>
                        <div class="tool-footnote">
                            Opens the integrated Pricing Orbit system.
                        </div>
                    </div>
                </article>
            </div>
        </section>

        <!-- Operations Tool Section - Katana (Prominent) -->
        <section class="operations-section">
            <div class="section-header-custom">
                <div>
                    <div class="section-title-custom">Operations Platform</div>
                    <div class="section-subtitle-custom">Your primary tool for ongoing business management</div>
                </div>
            </div>
            <article class="tool-card tool-card-primary">
                <div>
                    <div class="tool-pill" style="background: rgba(190, 171, 154, 0.2); border-color: var(--dw-warm-beige);">Business Operations</div>
                    <div class="tool-title" style="font-size: 24px;">Katana System</div>
                    <div class="tool-desc" style="font-size: 15px; line-height: 1.7;">
                        <strong>Your central operations hub.</strong> Unified business management platform connecting all operations through a central Hub.
                        Real-time KPI tracking, module communication, and scalable architecture. Most of your daily business operations run here.
                    </div>
                    <div class="tool-meta" style="margin-top: 16px;">
                        Use for · Daily operations · KPI tracking · Module management · HR · Finance · Projects · Workflow
                    </div>
                </div>
                <div class="tool-footer">
                    <a class="tool-button" href="{{ urls.katana }}" target="_blank" rel="noopener noreferrer" style="padding: 12px 24px; font-size: 14px;">
                        Open Katana →
                    </a>
                    <div class="tool-footnote">
                        Opens the Katana system in a new tab. This is where most business operations happen.
                    </div>
                </div>
            </article>
        </section>

        {% if ms_connected %}
        <!-- Microsoft 365 Integration Section -->
        <section class="ms365-section">
            <div class="ms365-section-title">Microsoft 365 Integration</div>
            <div class="ms365-grid">
                <!-- Recent Emails Widget -->
                <div class="ms365-widget">
                    <div class="ms365-widget-header">
                        <div class="ms365-widget-title">📧 Recent Emails</div>
                        <a href="{{ url_for('ms_email') }}" class="ms365-widget-link">View All</a>
                    </div>
                    {% if ms_data.recent_emails %}
                        {% for email in ms_data.recent_emails[:5] %}
                        <div class="ms365-item">
                            <div class="ms365-item-title">{{ email.subject or '(No Subject)' }}</div>
                            <div class="ms365-item-meta">
                                From: {{ email.from.emailAddress.name or email.from.emailAddress.address }}
                                {% if email.receivedDateTime %}
                                · {{ email.receivedDateTime[:10] }}
                                {% endif %}
                            </div>
                        </div>
                        {% endfor %}
                    {% else %}
                        <div class="ms365-empty">No recent emails</div>
                    {% endif %}
                </div>

                <!-- Calendar Events Widget -->
                <div class="ms365-widget">
                    <div class="ms365-widget-header">
                        <div class="ms365-widget-title">📅 Upcoming Events</div>
                        <a href="{{ url_for('ms_calendar') }}" class="ms365-widget-link">View Calendar</a>
                    </div>
                    {% if ms_data.calendar_events %}
                        {% for event in ms_data.calendar_events[:5] %}
                        <div class="ms365-item">
                            <div class="ms365-item-title">{{ event.subject or '(No Title)' }}</div>
                            <div class="ms365-item-meta">
                                {% if event.start.dateTime %}
                                {{ event.start.dateTime[:16] }}
                                {% elif event.isAllDay %}
                                All Day
                                {% endif %}
                                {% if event.location %}
                                · {{ event.location.displayName }}
                                {% endif %}
                            </div>
                        </div>
                        {% endfor %}
                    {% else %}
                        <div class="ms365-empty">No upcoming events</div>
                    {% endif %}
                </div>

                <!-- Files Widget -->
                <div class="ms365-widget">
                    <div class="ms365-widget-header">
                        <div class="ms365-widget-title">📁 Recent Files</div>
                        <a href="{{ url_for('ms_files') }}" class="ms365-widget-link">Browse Files</a>
                    </div>
                    {% if ms_data.recent_files %}
                        {% for file in ms_data.recent_files[:5] %}
                        <div class="ms365-item">
                            <div class="ms365-item-title">{{ file.name or file.remoteItem.name if file.remoteItem else 'File' }}</div>
                            <div class="ms365-item-meta">
                                {% if file.lastModifiedDateTime %}
                                Modified: {{ file.lastModifiedDateTime[:10] }}
                                {% endif %}
                            </div>
                        </div>
                        {% endfor %}
                    {% else %}
                        <div class="ms365-empty">No recent files</div>
                    {% endif %}
                </div>

                <!-- Tasks Widget -->
                <div class="ms365-widget">
                    <div class="ms365-widget-header">
                        <div class="ms365-widget-title">✓ Tasks</div>
                        <a href="{{ url_for('ms_tasks') }}" class="ms365-widget-link">View All</a>
                    </div>
                    {% if ms_data.tasks %}
                        {% for task in ms_data.tasks[:5] %}
                        <div class="ms365-item">
                            <div class="ms365-item-title">{{ task.title or '(No Title)' }}</div>
                            <div class="ms365-item-meta">
                                {% if task.dueDateTime %}
                                Due: {{ task.dueDateTime.dateTime[:10] if task.dueDateTime.dateTime else 'No due date' }}
                                {% endif %}
                            </div>
                        </div>
                        {% endfor %}
                    {% else %}
                        <div class="ms365-empty">No active tasks</div>
                    {% endif %}
                </div>

                <!-- Quick Actions Widget -->
                <div class="ms365-widget">
                    <div class="ms365-widget-header">
                        <div class="ms365-widget-title">⚡ Quick Actions</div>
                    </div>
                    <div style="display: flex; flex-direction: column; gap: 8px;">
                        <a href="{{ url_for('ms_email') }}" class="tool-button" style="text-align: center; text-decoration: none; margin-top: 0;">Open Outlook</a>
                        <a href="{{ url_for('ms_calendar') }}" class="tool-button" style="text-align: center; text-decoration: none; margin-top: 0;">Open Calendar</a>
                        <a href="{{ url_for('ms_files') }}" class="tool-button" style="text-align: center; text-decoration: none; margin-top: 0;">OneDrive & SharePoint</a>
                        <a href="{{ url_for('ms_contacts') }}" class="tool-button" style="text-align: center; text-decoration: none; margin-top: 0;">Contacts</a>
                        {% if ms_data.teams %}
                        <a href="{{ url_for('ms_teams') }}" class="tool-button" style="text-align: center; text-decoration: none; margin-top: 0;">Microsoft Teams</a>
                        {% endif %}
                    </div>
                </div>

                <!-- SharePoint Sites Widget -->
                {% if ms_data.sharepoint_sites %}
                <div class="ms365-widget">
                    <div class="ms365-widget-header">
                        <div class="ms365-widget-title">🌐 SharePoint Sites</div>
                        <a href="{{ url_for('ms_files') }}" class="ms365-widget-link">View All</a>
                    </div>
                    {% for site in ms_data.sharepoint_sites[:5] %}
                    <div class="ms365-item">
                        <div class="ms365-item-title">{{ site.displayName }}</div>
                        <div class="ms365-item-meta">
                            <a href="{{ site.webUrl }}" target="_blank" style="color: var(--dw-muted-teal); text-decoration: none;">Open Site →</a>
                        </div>
                    </div>
                    {% endfor %}
                </div>
                {% endif %}
            </div>
        </section>
        {% else %}
        <!-- Microsoft 365 Connect Prompt -->
        <section class="ms365-section">
            <div class="ms365-connect-prompt">
                <div class="ms365-connect-prompt-title">Connect Microsoft 365</div>
                <div class="ms365-connect-prompt-text">
                    Sign in with Microsoft 365 to access Outlook, Calendar, OneDrive, SharePoint, Teams, and more directly from the hub.
                </div>
                <a href="{{ url_for('auth_microsoft') }}" class="ms365-connect-button">
                    🔷 Connect Microsoft 365
                </a>
            </div>
        </section>
        {% endif %}
    </div>
</main>
{% endblock %}
"""

# Microsoft 365 Service Templates
ms_email_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <div style="margin-bottom: 24px;">
            <a href="{{ url_for('hub') }}" style="color: var(--dw-muted-teal); text-decoration: none; font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em;">← Back to Hub</a>
            <h1 style="font-family: var(--font-serif); font-size: 28px; color: var(--dw-deep-green); margin-top: 12px;">Outlook Email</h1>
        </div>
        <div class="ms365-widget">
            {% if emails %}
                {% for email in emails %}
                <div class="ms365-item">
                    <div class="ms365-item-title">{{ email.subject or '(No Subject)' }}</div>
                    <div class="ms365-item-meta">
                        From: {{ email.from.emailAddress.name or email.from.emailAddress.address }}<br>
                        Received: {{ email.receivedDateTime[:19] if email.receivedDateTime else 'Unknown' }}<br>
                        {% if email.bodyPreview %}
                        Preview: {{ email.bodyPreview[:200] }}...
                        {% endif %}
                    </div>
                </div>
                {% endfor %}
            {% else %}
                <div class="ms365-empty">No emails found</div>
            {% endif %}
        </div>
    </div>
</main>
{% endblock %}
"""

ms_calendar_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <div style="margin-bottom: 24px;">
            <a href="{{ url_for('hub') }}" style="color: var(--dw-muted-teal); text-decoration: none; font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em;">← Back to Hub</a>
            <h1 style="font-family: var(--font-serif); font-size: 28px; color: var(--dw-deep-green); margin-top: 12px;">Calendar</h1>
        </div>
        <div class="ms365-widget">
            {% if events %}
                {% for event in events %}
                <div class="ms365-item">
                    <div class="ms365-item-title">{{ event.subject or '(No Title)' }}</div>
                    <div class="ms365-item-meta">
                        {% if event.start.dateTime %}
                        Start: {{ event.start.dateTime[:19] }}<br>
                        End: {{ event.end.dateTime[:19] if event.end.dateTime else 'N/A' }}<br>
                        {% elif event.isAllDay %}
                        All Day Event<br>
                        {% endif %}
                        {% if event.location %}
                        Location: {{ event.location.displayName }}<br>
                        {% endif %}
                        {% if event.organizer %}
                        Organizer: {{ event.organizer.emailAddress.name or event.organizer.emailAddress.address }}
                        {% endif %}
                    </div>
                </div>
                {% endfor %}
            {% else %}
                <div class="ms365-empty">No calendar events found</div>
            {% endif %}
        </div>
    </div>
</main>
{% endblock %}
"""

ms_files_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <div style="margin-bottom: 24px;">
            <a href="{{ url_for('hub') }}" style="color: var(--dw-muted-teal); text-decoration: none; font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em;">← Back to Hub</a>
            <h1 style="font-family: var(--font-serif); font-size: 28px; color: var(--dw-deep-green); margin-top: 12px;">Files & Sites</h1>
        </div>
        {% if files %}
        <div class="ms365-widget" style="margin-bottom: 24px;">
            <div class="ms365-widget-header">
                <div class="ms365-widget-title">OneDrive Files</div>
            </div>
            {% for file in files %}
            <div class="ms365-item">
                <div class="ms365-item-title">{{ file.name or file.remoteItem.name if file.remoteItem else 'File' }}</div>
                <div class="ms365-item-meta">
                    {% if file.lastModifiedDateTime %}
                    Modified: {{ file.lastModifiedDateTime[:19] }}<br>
                    {% endif %}
                    {% if file.webUrl %}
                    <a href="{{ file.webUrl }}" target="_blank" style="color: var(--dw-muted-teal);">Open →</a>
                    {% endif %}
                </div>
            </div>
            {% endfor %}
        </div>
        {% endif %}
        {% if sites %}
        <div class="ms365-widget">
            <div class="ms365-widget-header">
                <div class="ms365-widget-title">SharePoint Sites</div>
            </div>
            {% for site in sites %}
            <div class="ms365-item">
                <div class="ms365-item-title">{{ site.displayName }}</div>
                <div class="ms365-item-meta">
                    {% if site.description %}
                    {{ site.description }}<br>
                    {% endif %}
                    <a href="{{ site.webUrl }}" target="_blank" style="color: var(--dw-muted-teal);">Open Site →</a>
                </div>
            </div>
            {% endfor %}
        </div>
        {% endif %}
    </div>
</main>
{% endblock %}
"""

ms_contacts_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <div style="margin-bottom: 24px;">
            <a href="{{ url_for('hub') }}" style="color: var(--dw-muted-teal); text-decoration: none; font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em;">← Back to Hub</a>
            <h1 style="font-family: var(--font-serif); font-size: 28px; color: var(--dw-deep-green); margin-top: 12px;">Contacts</h1>
        </div>
        <div class="ms365-widget">
            {% if contacts %}
                {% for contact in contacts %}
                <div class="ms365-item">
                    <div class="ms365-item-title">{{ contact.displayName or 'Unknown' }}</div>
                    <div class="ms365-item-meta">
                        {% if contact.emailAddresses %}
                        Email: {{ contact.emailAddresses[0].address if contact.emailAddresses else 'N/A' }}<br>
                        {% endif %}
                        {% if contact.companyName %}
                        Company: {{ contact.companyName }}<br>
                        {% endif %}
                        {% if contact.phoneNumbers %}
                        Phone: {{ contact.phoneNumbers[0].number if contact.phoneNumbers else 'N/A' }}
                        {% endif %}
                    </div>
                </div>
                {% endfor %}
            {% else %}
                <div class="ms365-empty">No contacts found</div>
            {% endif %}
        </div>
    </div>
</main>
{% endblock %}
"""

ms_tasks_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <div style="margin-bottom: 24px;">
            <a href="{{ url_for('hub') }}" style="color: var(--dw-muted-teal); text-decoration: none; font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em;">← Back to Hub</a>
            <h1 style="font-family: var(--font-serif); font-size: 28px; color: var(--dw-deep-green); margin-top: 12px;">Tasks</h1>
        </div>
        <div class="ms365-widget">
            {% if tasks %}
                {% for task in tasks %}
                <div class="ms365-item">
                    <div class="ms365-item-title">{{ task.title or '(No Title)' }}</div>
                    <div class="ms365-item-meta">
                        {% if task.dueDateTime %}
                        Due: {{ task.dueDateTime.dateTime[:10] if task.dueDateTime.dateTime else 'No due date' }}<br>
                        {% endif %}
                        {% if task.status %}
                        Status: {{ task.status }}<br>
                        {% endif %}
                        {% if task.importance %}
                        Importance: {{ task.importance }}
                        {% endif %}
                    </div>
                </div>
                {% endfor %}
            {% else %}
                <div class="ms365-empty">No tasks found</div>
            {% endif %}
        </div>
    </div>
</main>
{% endblock %}
"""

ms_teams_html = """
{% extends "base.html" %}
{% block main %}
<main class="content">
    <div class="content-inner">
        <div style="margin-bottom: 24px;">
            <a href="{{ url_for('hub') }}" style="color: var(--dw-muted-teal); text-decoration: none; font-size: 12px; text-transform: uppercase; letter-spacing: 0.1em;">← Back to Hub</a>
            <h1 style="font-family: var(--font-serif); font-size: 28px; color: var(--dw-deep-green); margin-top: 12px;">Microsoft Teams</h1>
        </div>
        <div class="ms365-widget">
            {% if teams %}
                {% for team in teams %}
                <div class="ms365-item">
                    <div class="ms365-item-title">{{ team.displayName or 'Unknown Team' }}</div>
                    <div class="ms365-item-meta">
                        {% if team.description %}
                        {{ team.description }}
                        {% endif %}
                    </div>
                </div>
                {% endfor %}
            {% else %}
                <div class="ms365-empty">No Teams found</div>
            {% endif %}
        </div>
    </div>
</main>
{% endblock %}
"""

# Context processor to make navigation variables available to all templates
@app.context_processor
def inject_navigation():
    return dict(
        kyi_available=KYI_AVAILABLE,
        outreach_available=OUTREACH_AVAILABLE,
        orbit_available=ORBIT_AVAILABLE
    )

# Register templates with Flask's loader
app.jinja_loader = DictLoader({
    "base.html": base_html,
    "login.html": login_html,
    "register.html": register_html,
    "hub.html": hub_html,
    "ms_email.html": ms_email_html,
    "ms_calendar.html": ms_calendar_html,
    "ms_files.html": ms_files_html,
    "ms_contacts.html": ms_contacts_html,
    "ms_tasks.html": ms_tasks_html,
    "ms_teams.html": ms_teams_html,
    "admin_users.html": admin_users_html,
})

# -------------------------------------------------------------------
# AUTHENTICATION
# -------------------------------------------------------------------
# Fallback demo credentials (use Microsoft 365 in production)
DEMO_EMAIL = os.environ.get("DWGC_DEMO_EMAIL", "partner@dwgrowthcapital.com")
DEMO_PASSWORD = os.environ.get("DWGC_DEMO_PASSWORD", "dwgc-demo-pass")

# Check if Microsoft 365 auth is configured
MS_AUTH_ENABLED = MSAL_AVAILABLE and MS_CLIENT_ID and MS_CLIENT_SECRET

def login_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not session.get("user_email"):
            return redirect(url_for("login"))
        return view_func(*args, **kwargs)
    return wrapper

def admin_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if not session.get("user_email"):
            return redirect(url_for("login"))
        # Check if user is admin
        user = TeamUser.query.filter_by(email=session.get("user_email")).first()
        if not user or user.role != "admin":
            flash("Admin access required.", "error")
            return redirect(url_for("hub"))
        return view_func(*args, **kwargs)
    return wrapper

def is_valid_dwgc_email(email):
    """Check if email is from an allowed DWGC domain"""
    if not email or "@" not in email:
        return False
    domain = email.split("@")[1].lower()
    return domain in [d.lower() for d in ALLOWED_EMAIL_DOMAINS]


# -------------------------------------------------------------------
# ROUTES
# -------------------------------------------------------------------
@app.route("/")
def index():
    if session.get("user_email"):
        return redirect(url_for("hub"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        # Check database for team user
        user = TeamUser.query.filter_by(email=email).first()
        
        if user and user.is_active:
            if user.check_password(password):
                session["user_email"] = user.email
                session["user_name"] = user.name
                session["user_role"] = user.role
                user.last_login = dt.datetime.utcnow()
                db.session.commit()
                return redirect(url_for("hub"))
            else:
                error = "Invalid password. Please check your access key."
        else:
            # Fallback to demo credentials for backward compatibility
            if email == DEMO_EMAIL.lower() and password == DEMO_PASSWORD:
                session["user_email"] = email
                session["user_name"] = "Demo User"
                session["user_role"] = "admin"
                return redirect(url_for("hub"))
            else:
                error = "Invalid credentials. Please check your email and access key, or register for a new account."

    return render_template("login.html", error=error, ms_auth_enabled=MS_AUTH_ENABLED)

@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    success = None
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        name = request.form.get("name", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        # Validate email domain
        if not is_valid_dwgc_email(email):
            error = f"Registration is only available for DWGC email addresses. Allowed domains: {', '.join(ALLOWED_EMAIL_DOMAINS)}"
        elif not name:
            error = "Please enter your name."
        elif len(password) < 8:
            error = "Password must be at least 8 characters long."
        elif password != confirm_password:
            error = "Passwords do not match."
        elif TeamUser.query.filter_by(email=email).first():
            error = "An account with this email already exists. Please log in instead."
        else:
            # Create new user
            new_user = TeamUser(
                email=email,
                name=name,
                role="member",
                is_active=True
            )
            new_user.set_password(password)
            db.session.add(new_user)
            db.session.commit()
            success = "Account created successfully! You can now log in."
            flash(success, "success")
            return redirect(url_for("login"))

    return render_template("register.html", error=error, success=success)

@app.route("/admin/users")
@admin_required
def admin_users():
    """Admin page to manage team members"""
    users = TeamUser.query.order_by(TeamUser.created_at.desc()).all()
    return render_template("admin_users.html", users=users)

@app.route("/admin/users/<int:user_id>/toggle", methods=["POST"])
@admin_required
def toggle_user(user_id):
    """Toggle user active status"""
    user = TeamUser.query.get_or_404(user_id)
    if user.email == session.get("user_email"):
        flash("You cannot deactivate your own account.", "error")
        return redirect(url_for("admin_users"))
    user.is_active = not user.is_active
    db.session.commit()
    status = "activated" if user.is_active else "deactivated"
    flash(f"User {user.email} has been {status}.", "success")
    return redirect(url_for("admin_users"))

@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def delete_user(user_id):
    """Delete a user"""
    user = TeamUser.query.get_or_404(user_id)
    if user.email == session.get("user_email"):
        flash("You cannot delete your own account.", "error")
        return redirect(url_for("admin_users"))
    email = user.email
    db.session.delete(user)
    db.session.commit()
    flash(f"User {email} has been deleted.", "success")
    return redirect(url_for("admin_users"))

@app.route("/admin/users/<int:user_id>/promote", methods=["POST"])
@admin_required
def promote_user(user_id):
    """Promote user to admin"""
    user = TeamUser.query.get_or_404(user_id)
    user.role = "admin"
    db.session.commit()
    flash(f"User {user.email} has been promoted to admin.", "success")
    return redirect(url_for("admin_users"))

@app.route("/admin/users/<int:user_id>/demote", methods=["POST"])
@admin_required
def demote_user(user_id):
    """Demote admin to member"""
    user = TeamUser.query.get_or_404(user_id)
    if user.email == session.get("user_email"):
        flash("You cannot demote your own account.", "error")
        return redirect(url_for("admin_users"))
    user.role = "member"
    db.session.commit()
    flash(f"User {user.email} has been demoted to member.", "success")
    return redirect(url_for("admin_users"))

@app.route("/auth/microsoft")
def auth_microsoft():
    """Initiate Microsoft 365 OAuth login"""
    if not MS_AUTH_ENABLED:
        if not MSAL_AVAILABLE:
            flash("Microsoft 365 authentication requires the 'msal' library. Please install it with: pip install msal requests", "error")
        elif not MS_CLIENT_ID or not MS_CLIENT_SECRET:
            flash("Microsoft 365 authentication requires MS_CLIENT_ID and MS_CLIENT_SECRET environment variables to be set.", "error")
        else:
            flash("Microsoft 365 authentication is not configured.", "warning")
        return redirect(url_for("login"))
    
    msal_app = get_msal_app()
    if not msal_app:
        if not MSAL_AVAILABLE:
            flash("Microsoft 365 authentication requires the 'msal' library. Please install it with: pip install msal requests", "error")
        elif not MS_CLIENT_ID or not MS_CLIENT_SECRET:
            flash("Microsoft 365 authentication requires MS_CLIENT_ID and MS_CLIENT_SECRET environment variables to be set.", "error")
        else:
            flash("Microsoft authentication setup error.", "error")
        return redirect(url_for("login"))
    
    # Generate auth URL
    auth_url = msal_app.get_authorization_request_url(
        scopes=MS_SCOPES,
        redirect_uri=MS_REDIRECT_URI
    )
    
    # Store state for CSRF protection
    session["ms_auth_state"] = os.urandom(16).hex()
    
    return redirect(auth_url)

@app.route("/auth/microsoft/callback")
def auth_microsoft_callback():
    """Handle Microsoft 365 OAuth callback"""
    if not MS_AUTH_ENABLED:
        return redirect(url_for("login"))
    
    code = request.args.get("code")
    error = request.args.get("error")
    
    if error:
        flash(f"Microsoft authentication error: {error}", "error")
        return redirect(url_for("login"))
    
    if not code:
        flash("Missing authorization code.", "error")
        return redirect(url_for("login"))
    
    msal_app = get_msal_app()
    if not msal_app:
        flash("Microsoft authentication setup error.", "error")
        return redirect(url_for("login"))
    
    try:
        # Exchange code for token
        result = msal_app.acquire_token_by_authorization_code(
            code,
            scopes=MS_SCOPES,
            redirect_uri=MS_REDIRECT_URI
        )
        
        if "access_token" in result:
            access_token = result["access_token"]
            
            # Get user information
            user_info = get_user_info(access_token)
            if user_info:
                session["user_email"] = user_info.get("mail") or user_info.get("userPrincipalName")
                session["user_name"] = user_info.get("displayName", "User")
                session["user_id"] = user_info.get("id")
                session["ms_access_token"] = access_token
                session["ms_refresh_token"] = result.get("refresh_token")
                session["ms_token_expiry"] = dt.datetime.utcnow() + dt.timedelta(seconds=result.get("expires_in", 3600))
                
                return redirect(url_for("hub"))
            else:
                flash("Could not retrieve user information.", "error")
        else:
            error_msg = result.get("error_description", "Authentication failed")
            flash(f"Microsoft authentication failed: {error_msg}", "error")
    except Exception as e:
        flash(f"Authentication error: {str(e)}", "error")
    
    return redirect(url_for("login"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/hub")
@login_required
def hub():
    # Get user info for dashboard
    user_name = session.get("user_name", "User")
    user_email = session.get("user_email", "")
    user_role = session.get("user_role", "member")
    ms_connected = bool(session.get("ms_access_token"))
    
    # Fetch Microsoft 365 data if connected
    ms_data = {}
    if ms_connected:
        try:
            ms_data = {
                "recent_emails": get_recent_emails(5) or [],
                "calendar_events": get_calendar_events(7) or [],
                "recent_files": get_onedrive_files(5) or [],
                "sharepoint_sites": get_sharepoint_sites(5) or [],
                "contacts": get_contacts(10) or [],
                "tasks": get_tasks(10) or [],
                "teams": get_teams_info() or [],
            }
        except Exception as e:
            print(f"Error fetching Microsoft 365 data: {e}")
            ms_data = {}
    
    # Get quick stats
    stats = {
        "kyi_available": KYI_AVAILABLE,
        "outreach_available": OUTREACH_AVAILABLE,
        "orbit_available": ORBIT_AVAILABLE,
    }
    
    return render_template(
        "hub.html",
        urls=DWGC_TOOL_URLS,
        user_name=user_name,
        user_email=user_email,
        user_role=user_role,
        ms_connected=ms_connected,
        ms_data=ms_data,
        stats=stats
    )

# Microsoft 365 Service Routes
@app.route("/ms/email")
@login_required
def ms_email():
    """View emails"""
    if not session.get("ms_access_token"):
        flash("Please sign in with Microsoft 365 to access email.", "warning")
        return redirect(url_for("hub"))
    
    emails = get_recent_emails(50) or []
    return render_template("ms_email.html", emails=emails)

@app.route("/ms/calendar")
@login_required
def ms_calendar():
    """View calendar"""
    if not session.get("ms_access_token"):
        flash("Please sign in with Microsoft 365 to access calendar.", "warning")
        return redirect(url_for("hub"))
    
    events = get_calendar_events(30) or []
    return render_template("ms_calendar.html", events=events)

@app.route("/ms/files")
@login_required
def ms_files():
    """View OneDrive files"""
    if not session.get("ms_access_token"):
        flash("Please sign in with Microsoft 365 to access files.", "warning")
        return redirect(url_for("hub"))
    
    files = get_onedrive_files(50) or []
    sites = get_sharepoint_sites(20) or []
    return render_template("ms_files.html", files=files, sites=sites)

@app.route("/ms/contacts")
@login_required
def ms_contacts():
    """View contacts"""
    if not session.get("ms_access_token"):
        flash("Please sign in with Microsoft 365 to access contacts.", "warning")
        return redirect(url_for("hub"))
    
    contacts = get_contacts(100) or []
    return render_template("ms_contacts.html", contacts=contacts)

@app.route("/ms/tasks")
@login_required
def ms_tasks():
    """View tasks"""
    if not session.get("ms_access_token"):
        flash("Please sign in with Microsoft 365 to access tasks.", "warning")
        return redirect(url_for("hub"))
    
    tasks = get_tasks(50) or []
    return render_template("ms_tasks.html", tasks=tasks)

@app.route("/ms/teams")
@login_required
def ms_teams():
    """View Teams"""
    if not session.get("ms_access_token"):
        flash("Please sign in with Microsoft 365 to access Teams.", "warning")
        return redirect(url_for("hub"))
    
    teams = get_teams_info() or []
    return render_template("ms_teams.html", teams=teams)


# -------------------------------------------------------------------
# ENTRY POINT
# -------------------------------------------------------------------
if __name__ == "__main__":
    app.run(host='0.0.0.0', port=5000, debug=True)

