# -*- coding: utf-8 -*-
from flask import Flask, render_template_string, request, redirect, url_for, flash
from datetime import datetime, date, timedelta
from sqlalchemy import create_engine, Column, Integer, String, DateTime, ForeignKey, Boolean, func
from sqlalchemy.orm import sessionmaker, relationship, declarative_base
import json
import os

# ---------------------------------------------------------
# SETUP
# ---------------------------------------------------------

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')

# Configure app to work when mounted under a prefix
# This allows url_for() to work correctly when app is mounted via DispatcherMiddleware
app.config['APPLICATION_ROOT'] = '/outreach'

# Add context processor to make url_for available in templates
@app.context_processor
def inject_url_for():
    from flask import url_for
    return dict(url_for=url_for)

# Configuration
DEBUG_MODE = os.environ.get('FLASK_DEBUG', 'False').lower() == 'true'
# Use instance folder for database when integrated into hub
db_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "instance", "katana_outreach.db")
engine = create_engine(f"sqlite:///{db_path}", echo=False)
Session = sessionmaker(bind=engine)
session = Session()
Base = declarative_base()

TOTAL_TARGET = 6700
TEAM_SIZE = 4
TOUCHPOINTS_PER_BUSINESS = 3  # Call, Email, Follow-up (customizable)
DAYS_PER_YEAR = 365
WEEKS_PER_YEAR = 52
MONTHS_PER_YEAR = 12


# ---------------------------------------------------------
# PACING CALCULATOR
# ---------------------------------------------------------

class PacingCalculator:
    """
    Handles all math and pacing calculations.
    Automatically recalculates when team size, targets, or timeframes change.
    """
    
    def __init__(self, total_target, team_size, touchpoints_per_business=3, 
                 days_per_year=365, weeks_per_year=52, months_per_year=12):
        self.total_target = total_target
        self.team_size = team_size
        self.touchpoints_per_business = touchpoints_per_business
        self.days_per_year = days_per_year
        self.weeks_per_year = weeks_per_year
        self.months_per_year = months_per_year
        self._recalculate()
    
    def _recalculate(self):
        """Automatically recalculates all targets when any parameter changes."""
        # Per-person targets
        self.per_person_yearly = self.total_target / self.team_size
        self.per_person_monthly = self.per_person_yearly / self.months_per_year
        self.per_person_weekly = self.per_person_yearly / self.weeks_per_year
        self.per_person_daily = self.per_person_yearly / self.days_per_year
        
        # Team targets
        self.team_monthly = self.total_target / self.months_per_year
        self.team_weekly = self.total_target / self.weeks_per_year
        self.team_daily = self.total_target / self.days_per_year
        
        # Total touchpoints needed (businesses * touchpoints per business)
        self.total_touchpoints = self.total_target * self.touchpoints_per_business
        self.per_person_touchpoints_yearly = self.total_touchpoints / self.team_size
        self.per_person_touchpoints_monthly = self.per_person_touchpoints_yearly / self.months_per_year
        self.per_person_touchpoints_weekly = self.per_person_touchpoints_yearly / self.weeks_per_year
        self.per_person_touchpoints_daily = self.per_person_touchpoints_yearly / self.days_per_year
    
    def update_team_size(self, new_size):
        """Update team size and recalculate."""
        self.team_size = new_size
        self._recalculate()
    
    def update_total_target(self, new_target):
        """Update total target and recalculate."""
        self.total_target = new_target
        self._recalculate()
    
    def update_touchpoints(self, new_touchpoints):
        """Update touchpoints per business and recalculate."""
        self.touchpoints_per_business = new_touchpoints
        self._recalculate()
    
    def get_pace_status(self, completed, target, threshold=0.1):
        """
        Determines if on pace, behind, or ahead.
        threshold: 10% variance allowed before alerting (customizable)
        Returns: ('status', 'message', 'percentage')
        """
        if target == 0:
            return ('unknown', 'No target set', 0)
        
        percentage = (completed / target) * 100 if target > 0 else 0
        variance = (completed - target) / target if target > 0 else 0
        
        if variance < -threshold:  # More than 10% behind
            return ('behind', 'Behind Schedule', percentage)
        elif variance > threshold:  # More than 10% ahead
            return ('ahead', 'Ahead of Pace', percentage)
        else:
            return ('on_pace', 'On Pace', percentage)
    
    def get_current_period_stats(self, session, period='day'):
        """
        Get stats for current period (day/week/month/year).
        Returns: (completed, target, status_info)
        """
        now = datetime.utcnow()
        
        if period == 'day':
            start = datetime.combine(date.today(), datetime.min.time())
            target = self.team_daily
        elif period == 'week':
            # Get start of current week (Monday)
            days_since_monday = now.weekday()
            start = datetime.combine((date.today() - timedelta(days=days_since_monday)), datetime.min.time())
            target = self.team_weekly
        elif period == 'month':
            start = datetime(now.year, now.month, 1)
            target = self.team_monthly
        else:  # year
            start = datetime(now.year, 1, 1)
            target = self.total_target
        
        completed = session.query(Log).filter(Log.timestamp >= start).count()
        status_info = self.get_pace_status(completed, target)
        
        return completed, target, status_info
    
    def get_per_person_stats(self, session, rep_name, period='day'):
        """
        Get stats for a specific rep for current period.
        Returns: (completed, target, status_info)
        """
        now = datetime.utcnow()
        
        if period == 'day':
            start = datetime.combine(date.today(), datetime.min.time())
            target = self.per_person_daily
        elif period == 'week':
            days_since_monday = now.weekday()
            start = datetime.combine((date.today() - timedelta(days=days_since_monday)), datetime.min.time())
            target = self.per_person_weekly
        elif period == 'month':
            start = datetime(now.year, now.month, 1)
            target = self.per_person_monthly
        else:  # year
            start = datetime(now.year, 1, 1)
            target = self.per_person_yearly
        
        # Get logs for this rep's leads
        rep_leads = session.query(Lead).filter_by(assigned_rep=rep_name).all()
        lead_ids = [lead.id for lead in rep_leads]
        
        if lead_ids:
            completed = session.query(Log).filter(
                Log.lead_id.in_(lead_ids),
                Log.timestamp >= start
            ).count()
        else:
            completed = 0
        
        status_info = self.get_pace_status(completed, target)
        
        return completed, target, status_info


# Initialize global pacing calculator
pacing_calc = PacingCalculator(
    total_target=TOTAL_TARGET,
    team_size=TEAM_SIZE,
    touchpoints_per_business=TOUCHPOINTS_PER_BUSINESS,
    days_per_year=DAYS_PER_YEAR,
    weeks_per_year=WEEKS_PER_YEAR,
    months_per_year=MONTHS_PER_YEAR
)


# ---------------------------------------------------------
# UTILITY FUNCTIONS
# ---------------------------------------------------------

def safe_commit(session, error_message="An error occurred while saving data."):
    """Safely commit database changes with error handling."""
    try:
        session.commit()
        return True
    except Exception as e:
        session.rollback()
        if DEBUG_MODE:
            print(f"Database error: {e}")
        return False


def validate_email(email):
    """Basic email validation."""
    if not email:
        return False
    return '@' in email and '.' in email.split('@')[1] if '@' in email else False


def sanitize_input(text, max_length=None):
    """Sanitize user input."""
    if not text:
        return ""
    # Remove potentially dangerous characters
    text = str(text).strip()
    if max_length:
        text = text[:max_length]
    return text


def get_pagination_params(request, default_per_page=50):
    """Get pagination parameters from request."""
    try:
        page = int(request.args.get('page', 1))
        per_page = int(request.args.get('per_page', default_per_page))
        page = max(1, page)
        per_page = max(1, min(per_page, 200))  # Limit max per_page
        return page, per_page
    except (ValueError, TypeError):
        return 1, default_per_page


# ---------------------------------------------------------
# DATABASE MODELS
# ---------------------------------------------------------

class Lead(Base):
    __tablename__ = "leads"
    id = Column(Integer, primary_key=True)
    business_name = Column(String, nullable=False)
    industry = Column(String)
    contact_name = Column(String)
    email = Column(String)
    phone = Column(String)
    source = Column(String)  # list, scraping, referral, event, etc.
    assigned_rep = Column(String)
    status = Column(String, default="Not Contacted")
    last_activity = Column(DateTime, default=datetime.utcnow)
    activity_count = Column(Integer, default=0)  # Cached count for performance
    notes = Column(String)
    tags = Column(String)  # JSON string for storing multiple tags
    
    logs = relationship("Log", backref="lead", cascade="all, delete-orphan")
    
    # Status options
    STATUS_OPTIONS = [
        "Not Contacted",
        "Attempted",
        "Connected",
        "Follow-up Needed",
        "Qualified Lead",
        "Not Interested",
        "Converted"
    ]
    
    # Source options
    SOURCE_OPTIONS = [
        "List",
        "Scraping",
        "Referral",
        "Event",
        "Website",
        "Social Media",
        "Cold Outreach",
        "Other"
    ]
    
    def get_tags(self):
        """Parse tags from JSON string."""
        if self.tags:
            try:
                return json.loads(self.tags)
            except (json.JSONDecodeError, TypeError, ValueError):
                return []
        return []
    
    def set_tags(self, tag_list):
        """Store tags as JSON string."""
        if tag_list:
            self.tags = json.dumps(tag_list)
        else:
            self.tags = None
    
    def update_activity_count(self, session):
        """Update cached activity count."""
        self.activity_count = session.query(Log).filter_by(lead_id=self.id).count()


class Log(Base):
    __tablename__ = "logs"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"))
    activity_type = Column(String)  # Call, Email, Follow-up, Meeting, LinkedIn, etc.
    outcome = Column(String)
    timestamp = Column(DateTime, default=datetime.utcnow)
    notes = Column(String)
    
    # Call-specific fields
    call_duration = Column(Integer)  # Duration in seconds
    call_outcome = Column(String)  # Connected, Voicemail, No Answer, Busy, etc.
    call_notes = Column(String)  # Detailed call notes
    
    # Email-specific fields
    email_subject = Column(String)
    email_opened = Column(Boolean, default=False)
    email_opened_count = Column(Integer, default=0)
    email_opened_at = Column(DateTime)  # First open time
    email_clicked = Column(Boolean, default=False)
    email_clicked_count = Column(Integer, default=0)
    email_clicked_at = Column(DateTime)  # First click time
    email_read_receipt = Column(Boolean, default=False)
    email_bounced = Column(Boolean, default=False)
    
    # Meeting-specific fields
    meeting_scheduled = Column(Boolean, default=False)
    meeting_date = Column(DateTime)
    meeting_duration = Column(Integer)  # Expected duration in minutes
    meeting_link = Column(String)  # Zoom, Teams, etc. link
    
    # Follow-up fields
    follow_up_needed = Column(Boolean, default=False)
    follow_up_date = Column(DateTime)
    
    # Attachments
    attachments = Column(String)  # JSON string for file paths/names
    
    # Automation triggers
    automation_triggered = Column(Boolean, default=False)
    automation_type = Column(String)  # follow_up_reminder, resend_sequence, engagement_alert
    
    def get_attachments(self):
        """Parse attachments from JSON string."""
        if self.attachments:
            try:
                return json.loads(self.attachments)
            except (json.JSONDecodeError, TypeError, ValueError):
                return []
        return []
    
    def set_attachments(self, attachment_list):
        """Store attachments as JSON string."""
        if attachment_list:
            self.attachments = json.dumps(attachment_list)
        else:
            self.attachments = None


class FollowUpReminder(Base):
    __tablename__ = "follow_up_reminders"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"))
    log_id = Column(Integer, ForeignKey("logs.id"))  # The log that triggered this reminder
    reminder_date = Column(DateTime, nullable=False)
    reminder_type = Column(String)  # follow_up, resend_sequence, etc.
    message = Column(String)  # Reminder message/note
    completed = Column(Boolean, default=False)
    completed_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    lead = relationship("Lead", backref="follow_up_reminders")
    log = relationship("Log", backref="follow_up_reminders")


class Task(Base):
    __tablename__ = "tasks"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"))
    assigned_rep = Column(String, nullable=False)
    task_type = Column(String)  # call, email, follow_up, meeting, etc.
    title = Column(String, nullable=False)
    description = Column(String)
    due_date = Column(DateTime)
    priority = Column(String, default="normal")  # high, normal, low
    completed = Column(Boolean, default=False)
    completed_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    lead = relationship("Lead", backref="tasks")


class Sequence(Base):
    __tablename__ = "sequences"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    description = Column(String)
    active = Column(Boolean, default=True)
    auto_send = Column(Boolean, default=True)  # Auto-send or manual trigger
    created_at = Column(DateTime, default=datetime.utcnow)
    
    steps = relationship("SequenceStep", backref="sequence", order_by="SequenceStep.step_order", cascade="all, delete-orphan")
    executions = relationship("SequenceExecution", backref="sequence", cascade="all, delete-orphan")


class SequenceStep(Base):
    __tablename__ = "sequence_steps"
    id = Column(Integer, primary_key=True)
    sequence_id = Column(Integer, ForeignKey("sequences.id"))
    step_order = Column(Integer, nullable=False)  # 1, 2, 3, etc.
    step_type = Column(String, default="email")  # email, sms
    subject = Column(String)  # For emails
    body = Column(String, nullable=False)  # Email/SMS body
    days_delay = Column(Integer, default=0)  # Days to wait before sending (0 = immediate)
    step_name = Column(String)  # e.g., "Intro Email", "Follow-up 1"
    
    logs = relationship("SequenceLog", backref="step", cascade="all, delete-orphan")


class SequenceExecution(Base):
    __tablename__ = "sequence_executions"
    id = Column(Integer, primary_key=True)
    sequence_id = Column(Integer, ForeignKey("sequences.id"))
    lead_id = Column(Integer, ForeignKey("leads.id"))
    current_step = Column(Integer, default=0)  # Which step we're on (0 = not started)
    started_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime)
    paused = Column(Boolean, default=False)  # Paused if rep logged contact
    stopped = Column(Boolean, default=False)  # Manually stopped
    
    lead = relationship("Lead", backref="sequence_executions")
    logs = relationship("SequenceLog", backref="execution", cascade="all, delete-orphan")


class SequenceLog(Base):
    __tablename__ = "sequence_logs"
    id = Column(Integer, primary_key=True)
    execution_id = Column(Integer, ForeignKey("sequence_executions.id"))
    step_id = Column(Integer, ForeignKey("sequence_steps.id"))
    sent_at = Column(DateTime, default=datetime.utcnow)
    opened = Column(Boolean, default=False)
    opened_at = Column(DateTime)
    opened_count = Column(Integer, default=0)
    clicked = Column(Boolean, default=False)
    clicked_at = Column(DateTime)
    clicked_count = Column(Integer, default=0)
    replied = Column(Boolean, default=False)
    replied_at = Column(DateTime)
    bounced = Column(Boolean, default=False)
    
    # Link to main Log entry if created
    log_id = Column(Integer, ForeignKey("logs.id"))
    log = relationship("Log", backref="sequence_logs")


class EmailTemplate(Base):
    __tablename__ = "email_templates"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)  # e.g., "Intro Email", "Follow-up 1", "Meeting Request"
    category = Column(String)  # intro, follow_up, meeting, value_prop, objection_handling, etc.
    subject = Column(String, nullable=False)
    body = Column(String, nullable=False)  # HTML or plain text
    is_default = Column(Boolean, default=False)  # Default template for category
    usage_count = Column(Integer, default=0)  # Track how often it's used
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Template variables available: {business_name}, {contact_name}, {industry}, {rep_name}, {company_name}, etc.


class GeneratedEmail(Base):
    __tablename__ = "generated_emails"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"))
    template_id = Column(Integer, ForeignKey("email_templates.id"))
    subject = Column(String, nullable=False)
    body = Column(String, nullable=False)  # Final rendered email
    status = Column(String, default="draft")  # draft, pending_review, approved, sent, rejected
    generated_by = Column(String)  # system, rep_name
    generated_at = Column(DateTime, default=datetime.utcnow)
    reviewed_by = Column(String)  # rep_name who reviewed
    reviewed_at = Column(DateTime)
    sent_at = Column(DateTime)
    log_id = Column(Integer, ForeignKey("logs.id"))  # Link to log entry when sent
    
    lead = relationship("Lead", backref="generated_emails")
    template = relationship("EmailTemplate", backref="generated_emails")
    log = relationship("Log", backref="generated_email")


Base.metadata.create_all(engine)


# ---------------------------------------------------------
# EMAIL TEMPLATE SYSTEM
# ---------------------------------------------------------

def render_email_template(template, lead, rep_name=None, company_name="Katana"):
    """
    Render email template with variable substitution.
    Available variables:
    - {business_name}
    - {contact_name}
    - {first_name} (extracted from contact_name)
    - {industry}
    - {rep_name}
    - {company_name}
    - {date}
    - {time}
    """
    if not template or not lead:
        return None, None
    
    # Extract first name from contact name
    first_name = ""
    if lead.contact_name:
        first_name = lead.contact_name.split()[0] if lead.contact_name.split() else ""
    
    # Prepare variables
    variables = {
        "business_name": lead.business_name or "Valued Customer",
        "contact_name": lead.contact_name or "",
        "first_name": first_name or "there",
        "industry": lead.industry or "your industry",
        "rep_name": rep_name or lead.assigned_rep or "our team",
        "company_name": company_name,
        "date": datetime.utcnow().strftime("%B %d, %Y"),
        "time": datetime.utcnow().strftime("%I:%M %p")
    }
    
    # Render subject and body
    subject = template.subject
    body = template.body
    
    for key, value in variables.items():
        subject = subject.replace(f"{{{key}}}", str(value))
        body = body.replace(f"{{{key}}}", str(value))
    
    return subject, body


def generate_email_for_lead(session, lead_id, template_id=None, category=None, rep_name=None):
    """
    Auto-generate an email for a lead based on template or category.
    Returns GeneratedEmail object.
    """
    lead = session.query(Lead).get(lead_id)
    if not lead or not lead.email:
        return None
    
    # Get template
    template = None
    if template_id:
        template = session.query(EmailTemplate).get(template_id)
    elif category:
        # Get default template for category
        template = session.query(EmailTemplate).filter_by(
            category=category,
            is_default=True
        ).first()
        if not template:
            # Get any template for category
            template = session.query(EmailTemplate).filter_by(
                category=category
            ).first()
    
    if not template:
        return None
    
    # Render template
    subject, body = render_email_template(template, lead, rep_name)
    if not subject or not body:
        return None
    
    # Create generated email
    generated = GeneratedEmail(
        lead_id=lead_id,
        template_id=template.id,
        subject=subject,
        body=body,
        status="pending_review",
        generated_by="system",
        generated_at=datetime.utcnow()
    )
    
    session.add(generated)
    session.commit()
    
    # Update template usage count
    template.usage_count += 1
    session.commit()
    
    return generated


def auto_generate_emails_for_workflow(session, rep_name):
    """
    Auto-generate emails for all leads in a rep's workflow that need communication.
    Returns list of generated emails.
    """
    generated = []
    
    # Get rep's leads
    rep_leads = session.query(Lead).filter_by(assigned_rep=rep_name).all()
    
    for lead in rep_leads:
        if not lead.email:
            continue
        
        # Determine what email to generate based on lead status
        category = None
        if lead.status == "Not Contacted":
            category = "intro"
        elif lead.status == "Attempted":
            category = "follow_up"
        elif lead.status == "Follow-up Needed":
            category = "follow_up"
        elif lead.status == "Connected":
            category = "value_prop"
        
        # Check if we already have a pending email for this lead
        existing = session.query(GeneratedEmail).filter_by(
            lead_id=lead.id,
            status="pending_review"
        ).first()
        
        if existing:
            continue
        
        # Generate email
        gen_email = generate_email_for_lead(session, lead.id, category=category, rep_name=rep_name)
        if gen_email:
            generated.append(gen_email)
    
    return generated


def initialize_default_templates(session):
    """Initialize default email templates if they don't exist."""
    templates = [
        {
            "name": "Intro Email - Generic",
            "category": "intro",
            "subject": "Quick introduction - {business_name}",
            "body": """Hi {first_name},

I hope this email finds you well. My name is {rep_name} from {company_name}, and I wanted to reach out because we've helped similar businesses in {industry} achieve significant results.

I'd love to learn more about {business_name} and see if there's a way we can help you [achieve specific goal].

Would you be open to a quick 15-minute conversation this week?

Best regards,
{rep_name}
{company_name}""",
            "is_default": True
        },
        {
            "name": "Follow-up Email - No Response",
            "category": "follow_up",
            "subject": "Re: {business_name} - Quick follow-up",
            "body": """Hi {first_name},

I wanted to follow up on my previous email about how {company_name} can help {business_name}.

I know you're busy, so I'll keep this brief. We specialize in helping {industry} companies [specific value proposition].

Would a quick 10-minute call work for you this week? I'm happy to work around your schedule.

Best,
{rep_name}""",
            "is_default": True
        },
        {
            "name": "Value Proposition Email",
            "category": "value_prop",
            "subject": "How {business_name} can [achieve goal]",
            "body": """Hi {first_name},

Thanks for connecting! Based on our conversation, I wanted to share how {company_name} has helped similar {industry} businesses:

• [Benefit 1]
• [Benefit 2]
• [Benefit 3]

I'd love to show you how this could work for {business_name}. Are you available for a brief call this week?

Best regards,
{rep_name}
{company_name}""",
            "is_default": True
        },
        {
            "name": "Meeting Request Email",
            "category": "meeting",
            "subject": "Quick call to discuss {business_name}",
            "body": """Hi {first_name},

I'd love to schedule a brief call to discuss how we can help {business_name} [achieve specific goal].

I'm available:
• [Day/Time option 1]
• [Day/Time option 2]
• [Day/Time option 3]

Or let me know what works best for you.

Looking forward to speaking!

Best,
{rep_name}
{company_name}""",
            "is_default": True
        },
        {
            "name": "Final Follow-up Email",
            "category": "final_follow_up",
            "subject": "Last attempt - {business_name}",
            "body": """Hi {first_name},

I've reached out a few times about how {company_name} can help {business_name}, but I haven't heard back.

I don't want to be a bother, so this will be my last email. If you're interested in learning more, just reply and I'll be happy to help.

If not, no worries - I'll remove you from my list.

Best regards,
{rep_name}
{company_name}""",
            "is_default": True
        }
    ]
    
    for template_data in templates:
        existing = session.query(EmailTemplate).filter_by(
            name=template_data["name"]
        ).first()
        
        if not existing:
            template = EmailTemplate(**template_data)
            session.add(template)
    
    session.commit()


# Initialize default templates on startup
try:
    initialize_default_templates(session)
except:
    pass  # Templates may already exist


# ---------------------------------------------------------
# SEQUENCE AUTOMATION SYSTEM
# ---------------------------------------------------------

def process_sequences(session):
    """
    Process all active sequences and send next steps.
    Should be called periodically (e.g., via cron job).
    """
    now = datetime.utcnow()
    processed = []
    
    # Get all active executions that aren't paused or stopped
    active_executions = session.query(SequenceExecution).filter(
        SequenceExecution.paused == False,
        SequenceExecution.stopped == False
    ).all()
    
    for execution in active_executions:
        sequence = execution.sequence
        if not sequence.active or not sequence.auto_send:
            continue
        
        lead = execution.lead
        if not lead or not lead.email:
            continue
        
        # Get next step to send
        next_step_order = execution.current_step + 1
        next_step = session.query(SequenceStep).filter_by(
            sequence_id=sequence.id,
            step_order=next_step_order
        ).first()
        
        if not next_step:
            # Sequence completed
            execution.completed_at = now
            session.commit()
            continue
        
        # Check if it's time to send (based on days_delay)
        if execution.current_step == 0:
            # First step - send immediately if just started
            send_time = execution.started_at
        else:
            # Get last sent step
            last_log = session.query(SequenceLog).filter_by(
                execution_id=execution.id
            ).order_by(SequenceLog.sent_at.desc()).first()
            
            if not last_log:
                send_time = execution.started_at
            else:
                send_time = last_log.sent_at + timedelta(days=next_step.days_delay)
        
        # Check if it's time to send
        if now >= send_time:
            # Send the step
            log_entry = send_sequence_step(session, execution, next_step, lead)
            if log_entry:
                execution.current_step = next_step_order
                processed.append({
                    "execution_id": execution.id,
                    "lead_id": lead.id,
                    "lead_name": lead.business_name,
                    "step": next_step.step_name or f"Step {next_step_order}",
                    "sequence": sequence.name
                })
    
    session.commit()
    return processed


def send_sequence_step(session, execution, step, lead):
    """Send a sequence step (email or SMS) and create log entry."""
    # Create sequence log
    seq_log = SequenceLog(
        execution_id=execution.id,
        step_id=step.id,
        sent_at=datetime.utcnow()
    )
    session.add(seq_log)
    session.commit()
    
    # Create main log entry
    log_entry = Log(
        lead_id=lead.id,
        activity_type="Email" if step.step_type == "email" else "SMS",
        outcome="Sequence: " + (step.step_name or f"Step {step.step_order}"),
        notes=f"Auto-sent from sequence: {execution.sequence.name}",
        email_subject=step.subject if step.step_type == "email" else None,
        automation_triggered=True,
        automation_type="sequence"
    )
    session.add(log_entry)
    session.commit()
    
    # Link sequence log to main log
    seq_log.log_id = log_entry.id
    lead.last_activity = datetime.utcnow()
    lead.update_activity_count(session)
    session.commit()
    
    # In a real system, you would actually send the email/SMS here
    # For now, we just log it
    
    return seq_log


def check_and_pause_sequences(session, lead_id):
    """
    Check if rep logged contact and pause sequences for this lead.
    Called when a rep logs an activity manually.
    """
    # Get all active executions for this lead
    executions = session.query(SequenceExecution).filter_by(
        lead_id=lead_id,
        paused=False,
        stopped=False
    ).all()
    
    for execution in executions:
        execution.paused = True
        session.commit()


def mark_sequence_reply(session, lead_id, replied_at=None):
    """
    Mark sequence as replied and notify rep.
    Called when an email reply is detected.
    """
    if not replied_at:
        replied_at = datetime.utcnow()
    
    # Find most recent sequence log for this lead
    execution = session.query(SequenceExecution).filter_by(
        lead_id=lead_id,
        stopped=False
    ).order_by(SequenceExecution.started_at.desc()).first()
    
    if execution:
        # Get most recent log
        seq_log = session.query(SequenceLog).filter_by(
            execution_id=execution.id
        ).order_by(SequenceLog.sent_at.desc()).first()
        
        if seq_log and not seq_log.replied:
            seq_log.replied = True
            seq_log.replied_at = replied_at
            
            # Create notification log
            lead = execution.lead
            notification = Log(
                lead_id=lead_id,
                activity_type="Automation",
                outcome="Reply Received",
                notes=f"Reply received to sequence: {execution.sequence.name}. Rep should follow up!",
                automation_triggered=True,
                automation_type="reply_notification"
            )
            session.add(notification)
            lead.last_activity = datetime.utcnow()
            session.commit()


def update_sequence_email_tracking(session, seq_log_id, event_type, count=1):
    """Update email tracking for sequence logs."""
    seq_log = session.query(SequenceLog).get(seq_log_id)
    if not seq_log:
        return False
    
    now = datetime.utcnow()
    
    if event_type == 'open':
        seq_log.opened = True
        seq_log.opened_count = (seq_log.opened_count or 0) + count
        if not seq_log.opened_at:
            seq_log.opened_at = now
        # Also update main log if linked
        if seq_log.log_id:
            update_email_tracking(session, seq_log.log_id, 'open', count)
    
    elif event_type == 'click':
        seq_log.clicked = True
        seq_log.clicked_count = (seq_log.clicked_count or 0) + count
        if not seq_log.clicked_at:
            seq_log.clicked_at = now
        if seq_log.log_id:
            update_email_tracking(session, seq_log.log_id, 'click', count)
    
    elif event_type == 'reply':
        mark_sequence_reply(session, seq_log.execution.lead_id, now)
    
    elif event_type == 'bounce':
        seq_log.bounced = True
        if seq_log.log_id:
            update_email_tracking(session, seq_log.log_id, 'bounce', count)
    
    session.commit()
    return True


# ---------------------------------------------------------
# AUTOMATION TRIGGER SYSTEM
# ---------------------------------------------------------

def create_follow_up_reminder(session, lead_id, log_id, days_from_now, reminder_type="follow_up", message=""):
    """Create a follow-up reminder."""
    reminder_date = datetime.utcnow() + timedelta(days=days_from_now)
    reminder = FollowUpReminder(
        lead_id=lead_id,
        log_id=log_id,
        reminder_date=reminder_date,
        reminder_type=reminder_type,
        message=message
    )
    session.add(reminder)
    session.commit()
    return reminder


def check_and_process_automations(session):
    """
    Check for automation triggers and process them.
    This should be called periodically (e.g., via cron job or scheduled task).
    """
    now = datetime.utcnow()
    processed = []
    
    # Check for due follow-up reminders
    due_reminders = session.query(FollowUpReminder).filter(
        FollowUpReminder.completed == False,
        FollowUpReminder.reminder_date <= now
    ).all()
    
    for reminder in due_reminders:
        lead = reminder.lead
        if lead:
            # Create notification log
            notification_log = Log(
                lead_id=lead.id,
                activity_type="Automation",
                outcome="Follow-up Reminder",
                notes=f"Automated reminder: {reminder.message or 'Follow-up needed'}",
                automation_triggered=True,
                automation_type="follow_up_reminder"
            )
            session.add(notification_log)
            lead.last_activity = datetime.utcnow()
            processed.append({
                "type": "follow_up_reminder",
                "lead_id": lead.id,
                "lead_name": lead.business_name,
                "rep": lead.assigned_rep,
                "message": reminder.message
            })
    
    # Check for emails that need resend (no response in 7 days)
    seven_days_ago = now - timedelta(days=7)
    email_logs = session.query(Log).filter(
        Log.activity_type == "Email",
        Log.timestamp <= seven_days_ago,
        Log.email_opened == False,
        Log.automation_triggered == False
    ).all()
    
    for log in email_logs:
        lead = log.lead
        if lead and lead.status not in ["Not Interested", "Converted"]:
            # Check if there's already a resend reminder
            existing = session.query(FollowUpReminder).filter_by(
                lead_id=lead.id,
                log_id=log.id,
                reminder_type="resend_sequence",
                completed=False
            ).first()
            
            if not existing:
                # Create resend reminder
                create_follow_up_reminder(
                    session, lead.id, log.id, 0,
                    reminder_type="resend_sequence",
                    message="No response in 7 days - resend email sequence"
                )
                processed.append({
                    "type": "resend_sequence",
                    "lead_id": lead.id,
                    "lead_name": lead.business_name,
                    "rep": lead.assigned_rep
                })
                log.automation_triggered = True
    
    # Check for high email engagement (opened more than twice)
    email_logs_engaged = session.query(Log).filter(
        Log.activity_type == "Email",
        Log.email_opened_count > 2,
        Log.automation_triggered == False
    ).all()
    
    for log in email_logs_engaged:
        lead = log.lead
        if lead:
            # Create engagement alert
            alert_log = Log(
                lead_id=lead.id,
                activity_type="Automation",
                outcome="Engagement Alert",
                notes=f"Email opened {log.email_opened_count} times - high engagement detected!",
                automation_triggered=True,
                automation_type="engagement_alert"
            )
            session.add(alert_log)
            lead.last_activity = datetime.utcnow()
            processed.append({
                "type": "engagement_alert",
                "lead_id": lead.id,
                "lead_name": lead.business_name,
                "rep": lead.assigned_rep,
                "open_count": log.email_opened_count
            })
            log.automation_triggered = True
    
    session.commit()
    return processed


def update_email_tracking(session, log_id, event_type, count=1):
    """
    Update email tracking (open, click, etc.)
    event_type: 'open', 'click', 'read_receipt', 'bounce'
    """
    log = session.query(Log).get(log_id)
    if not log:
        return False
    
    now = datetime.utcnow()
    
    if event_type == 'open':
        log.email_opened = True
        log.email_opened_count = (log.email_opened_count or 0) + count
        if not log.email_opened_at:
            log.email_opened_at = now
        # Trigger engagement alert if opened more than twice
        if log.email_opened_count > 2 and not log.automation_triggered:
            check_and_process_automations(session)
    
    elif event_type == 'click':
        log.email_clicked = True
        log.email_clicked_count = (log.email_clicked_count or 0) + count
        if not log.email_clicked_at:
            log.email_clicked_at = now
    
    elif event_type == 'read_receipt':
        log.email_read_receipt = True
    
    elif event_type == 'bounce':
        log.email_bounced = True
    
    session.commit()
    return True


# ---------------------------------------------------------
# WORKFLOW GENERATOR
# ---------------------------------------------------------

def get_smart_queue(session, limit=20, rep_name=None):
    """
    Get smart prioritized queue of next best actions.
    Prioritizes: Overdue > Follow-ups due today > New leads > High-value targets
    """
    queue = []
    now = datetime.utcnow()
    today_start = datetime.combine(date.today(), datetime.min.time())
    
    # Get all leads or rep's leads
    if rep_name:
        all_leads = session.query(Lead).filter_by(assigned_rep=rep_name).all()
    else:
        all_leads = session.query(Lead).all()
    
    for lead in all_leads:
        priority = "low"
        reason = ""
        score = 0
        
        # Priority 1: Overdue follow-ups
        overdue_reminders = [r for r in lead.follow_up_reminders 
                          if not r.completed and r.reminder_date < now]
        if overdue_reminders:
            days_overdue = (now - overdue_reminders[0].reminder_date).days
            priority = "high"
            reason = f"Overdue follow-up ({days_overdue} days)"
            score = 1000 - days_overdue  # Higher score for more overdue
            queue.append({"lead": lead, "priority": priority, "reason": reason, "score": score})
            continue
        
        # Priority 2: Follow-ups due today
        today_reminders = [r for r in lead.follow_up_reminders 
                          if not r.completed and r.reminder_date.date() == date.today()]
        if today_reminders:
            priority = "high"
            reason = "Follow-up due today"
            score = 800
            queue.append({"lead": lead, "priority": priority, "reason": reason, "score": score})
            continue
        
        # Priority 3: New leads (not contacted)
        if lead.status == "Not Contacted" and not lead.last_activity:
            priority = "medium"
            reason = "New lead - not contacted"
            score = 600
            queue.append({"lead": lead, "priority": priority, "reason": reason, "score": score})
            continue
        
        # Priority 4: Qualified leads needing attention
        if lead.status == "Qualified Lead":
            days_since_activity = (now - lead.last_activity).days if lead.last_activity else 999
            if days_since_activity > 7:
                priority = "medium"
                reason = f"Qualified lead - no activity in {days_since_activity} days"
                score = 500 - days_since_activity
                queue.append({"lead": lead, "priority": priority, "reason": reason, "score": score})
                continue
        
        # Priority 5: Connected leads needing follow-up
        if lead.status == "Connected":
            days_since_activity = (now - lead.last_activity).days if lead.last_activity else 999
            if days_since_activity > 3:
                priority = "medium"
                reason = f"Connected - follow up needed ({days_since_activity} days)"
                score = 400 - days_since_activity
                queue.append({"lead": lead, "priority": priority, "reason": reason, "score": score})
                continue
    
    # Sort by score (highest first) and return top N
    queue.sort(key=lambda x: x['score'], reverse=True)
    return queue[:limit]


def generate_daily_workflow(session, rep_name):
    """
    Generate daily workflow for a rep.
    Returns a dict with all task categories.
    """
    today = date.today()
    today_start = datetime.combine(today, datetime.min.time())
    today_end = datetime.combine(today, datetime.max.time())
    
    workflow = {
        "new_leads": [],
        "call_targets": [],
        "email_targets": [],
        "follow_ups_due": [],
        "deals_pending": [],
        "overdue_tasks": [],
        "meetings_scheduled": []
    }
    
    # Get rep's leads
    rep_leads = session.query(Lead).filter_by(assigned_rep=rep_name).all()
    lead_ids = [lead.id for lead in rep_leads]
    
    if not lead_ids:
        return workflow
    
    # 1. New leads assigned today
    workflow["new_leads"] = [
        lead for lead in rep_leads
        if lead.last_activity and lead.last_activity.date() == today
    ]
    
    # 2. Today's call targets (leads that need calls)
    # Leads with status "Not Contacted", "Attempted", or "Follow-up Needed"
    call_statuses = ["Not Contacted", "Attempted", "Follow-up Needed"]
    workflow["call_targets"] = [
        lead for lead in rep_leads
        if lead.status in call_statuses
    ]
    
    # 3. Today's email targets (similar logic)
    workflow["email_targets"] = [
        lead for lead in rep_leads
        if lead.status in call_statuses and lead.email
    ]
    
    # 4. Follow-ups due today
    due_reminders = session.query(FollowUpReminder).filter(
        FollowUpReminder.lead_id.in_(lead_ids),
        FollowUpReminder.completed == False,
        FollowUpReminder.reminder_date >= today_start,
        FollowUpReminder.reminder_date <= today_end
    ).all()
    workflow["follow_ups_due"] = [reminder.lead for reminder in due_reminders if reminder.lead]
    
    # 5. Deals pending conversation (Qualified Leads that need follow-up)
    workflow["deals_pending"] = [
        lead for lead in rep_leads
        if lead.status == "Qualified Lead"
    ]
    
    # 6. Overdue tasks (follow-ups past due date)
    overdue_reminders = session.query(FollowUpReminder).filter(
        FollowUpReminder.lead_id.in_(lead_ids),
        FollowUpReminder.completed == False,
        FollowUpReminder.reminder_date < today_start
    ).all()
    workflow["overdue_tasks"] = [reminder.lead for reminder in overdue_reminders if reminder.lead]
    
    # 7. Meetings scheduled today
    today_meetings = session.query(Log).filter(
        Log.lead_id.in_(lead_ids),
        Log.activity_type == "Meeting",
        Log.meeting_scheduled == True,
        Log.meeting_date >= today_start,
        Log.meeting_date <= today_end
    ).all()
    workflow["meetings_scheduled"] = [meeting.lead for meeting in today_meetings if meeting.lead]
    
    return workflow


def get_dialer_queue(session, rep_name):
    """
    Get prioritized queue for dialer view.
    Priority: Overdue > Follow-ups due > New leads > Call targets
    """
    workflow = generate_daily_workflow(session, rep_name)
    
    # Combine and prioritize
    queue = []
    
    # Priority 1: Overdue tasks
    for lead in workflow["overdue_tasks"]:
        if lead not in queue:
            queue.append({"lead": lead, "priority": 1, "reason": "Overdue"})
    
    # Priority 2: Follow-ups due today
    for lead in workflow["follow_ups_due"]:
        if lead not in [q["lead"] for q in queue]:
            queue.append({"lead": lead, "priority": 2, "reason": "Follow-up Due"})
    
    # Priority 3: New leads
    for lead in workflow["new_leads"]:
        if lead not in [q["lead"] for q in queue]:
            queue.append({"lead": lead, "priority": 3, "reason": "New Lead"})
    
    # Priority 4: Call targets
    for lead in workflow["call_targets"]:
        if lead not in [q["lead"] for q in queue]:
            queue.append({"lead": lead, "priority": 4, "reason": "Call Target"})
    
    return queue


# ---------------------------------------------------------
# PERFORMANCE METRICS CALCULATOR
# ---------------------------------------------------------

def get_rep_metrics(session, rep_name, period='day'):
    """
    Get comprehensive metrics for a rep.
    period: 'day', 'week', 'month', 'all'
    """
    now = datetime.utcnow()
    
    # Determine date range
    if period == 'day':
        start = datetime.combine(date.today(), datetime.min.time())
    elif period == 'week':
        days_since_monday = now.weekday()
        start = datetime.combine((date.today() - timedelta(days=days_since_monday)), datetime.min.time())
    elif period == 'month':
        start = datetime(now.year, now.month, 1)
    else:  # all
        start = datetime(2000, 1, 1)  # Far back date
    
    # Get rep's leads
    rep_leads = session.query(Lead).filter_by(assigned_rep=rep_name).all()
    lead_ids = [lead.id for lead in rep_leads] if rep_leads else []
    
    if not lead_ids:
        return {
            "calls_made": 0,
            "emails_sent": 0,
            "follow_ups_completed": 0,
            "new_leads_touched": 0,
            "conversion_rate": 0,
            "total_activities": 0,
            "qualified_leads": 0,
            "meetings_set": 0,
            "converted": 0
        }
    
    # Calls made
    calls = session.query(Log).filter(
        Log.lead_id.in_(lead_ids),
        Log.activity_type == "Call",
        Log.timestamp >= start
    ).count()
    
    # Emails sent
    emails = session.query(Log).filter(
        Log.lead_id.in_(lead_ids),
        Log.activity_type == "Email",
        Log.timestamp >= start
    ).count()
    
    # Follow-ups completed
    follow_ups = session.query(FollowUpReminder).join(Lead).filter(
        Lead.assigned_rep == rep_name,
        FollowUpReminder.completed == True,
        FollowUpReminder.completed_at >= start
    ).count()
    
    # New leads touched (leads with first activity in period)
    new_leads_touched = session.query(Log).filter(
        Log.lead_id.in_(lead_ids),
        Log.timestamp >= start
    ).distinct(Log.lead_id).count()
    
    # Conversion metrics
    qualified_leads = len([l for l in rep_leads if l.status == "Qualified Lead"])
    converted = len([l for l in rep_leads if l.status == "Converted"])
    total_leads = len(rep_leads)
    conversion_rate = (converted / total_leads * 100) if total_leads > 0 else 0
    
    # Meetings set
    meetings_set = session.query(Log).filter(
        Log.lead_id.in_(lead_ids),
        Log.activity_type == "Meeting",
        Log.meeting_scheduled == True,
        Log.timestamp >= start
    ).count()
    
    # Total activities
    total_activities = session.query(Log).filter(
        Log.lead_id.in_(lead_ids),
        Log.timestamp >= start
    ).count()
    
    return {
        "calls_made": calls,
        "emails_sent": emails,
        "follow_ups_completed": follow_ups,
        "new_leads_touched": new_leads_touched,
        "conversion_rate": conversion_rate,
        "total_activities": total_activities,
        "qualified_leads": qualified_leads,
        "meetings_set": meetings_set,
        "converted": converted,
        "total_leads": total_leads
    }


def get_activity_heatmap(session, rep_name, days=30):
    """Get activity heatmap data for last N days."""
    end_date = date.today()
    start_date = end_date - timedelta(days=days-1)
    
    rep_leads = session.query(Lead).filter_by(assigned_rep=rep_name).all()
    lead_ids = [lead.id for lead in rep_leads] if rep_leads else []
    
    if not lead_ids:
        return {}
    
    # Get all activities in date range
    activities = session.query(Log).filter(
        Log.lead_id.in_(lead_ids),
        Log.timestamp >= datetime.combine(start_date, datetime.min.time()),
        Log.timestamp <= datetime.combine(end_date, datetime.max.time())
    ).all()
    
    # Group by date
    heatmap = {}
    for activity in activities:
        activity_date = activity.timestamp.date()
        if activity_date not in heatmap:
            heatmap[activity_date] = 0
        heatmap[activity_date] += 1
    
    return heatmap


def get_team_metrics(session):
    """Get team-level metrics."""
    all_leads = session.query(Lead).all()
    all_logs = session.query(Log).all()
    
    # Total outreach progress
    total_activities = len(all_logs)
    total_leads_contacted = len(set(log.lead_id for log in all_logs))
    
    # Pipeline summary
    pipeline = {
        "not_contacted": len([l for l in all_leads if l.status == "Not Contacted"]),
        "attempted": len([l for l in all_leads if l.status == "Attempted"]),
        "connected": len([l for l in all_leads if l.status == "Connected"]),
        "follow_up_needed": len([l for l in all_leads if l.status == "Follow-up Needed"]),
        "qualified_leads": len([l for l in all_leads if l.status == "Qualified Lead"]),
        "meetings_set": len([l for l in all_leads if any(log.activity_type == "Meeting" and log.meeting_scheduled for log in l.logs)]),
        "converted": len([l for l in all_leads if l.status == "Converted"]),
        "not_interested": len([l for l in all_leads if l.status == "Not Interested"])
    }
    
    # Industry breakdown
    industries = {}
    for lead in all_leads:
        if lead.industry:
            if lead.industry not in industries:
                industries[lead.industry] = {"total": 0, "qualified": 0, "converted": 0}
            industries[lead.industry]["total"] += 1
            if lead.status == "Qualified Lead":
                industries[lead.industry]["qualified"] += 1
            if lead.status == "Converted":
                industries[lead.industry]["converted"] += 1
    
    # Daily/weekly pacing
    today = date.today()
    today_start = datetime.combine(today, datetime.min.time())
    days_since_monday = datetime.utcnow().weekday()
    week_start = datetime.combine((today - timedelta(days=days_since_monday)), datetime.min.time())
    
    daily_activities = session.query(Log).filter(Log.timestamp >= today_start).count()
    weekly_activities = session.query(Log).filter(Log.timestamp >= week_start).count()
    
    return {
        "total_activities": total_activities,
        "total_leads_contacted": total_leads_contacted,
        "pipeline": pipeline,
        "industries": industries,
        "daily_activities": daily_activities,
        "weekly_activities": weekly_activities
    }


def get_leaderboard(session, period='week'):
    """Get performance leaderboard for all reps."""
    now = datetime.utcnow()
    
    if period == 'day':
        start = datetime.combine(date.today(), datetime.min.time())
    elif period == 'week':
        days_since_monday = now.weekday()
        start = datetime.combine((date.today() - timedelta(days=days_since_monday)), datetime.min.time())
    elif period == 'month':
        start = datetime(now.year, now.month, 1)
    else:
        start = datetime(2000, 1, 1)
    
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    leaderboard = []
    for rep in reps:
        metrics = get_rep_metrics(session, rep, period)
        leaderboard.append({
            "rep": rep,
            "calls": metrics["calls_made"],
            "emails": metrics["emails_sent"],
            "activities": metrics["total_activities"],
            "conversion_rate": metrics["conversion_rate"],
            "qualified": metrics["qualified_leads"],
            "converted": metrics["converted"]
        })
    
    # Sort by total activities
    leaderboard.sort(key=lambda x: x["activities"], reverse=True)
    
    return leaderboard


# ---------------------------------------------------------
# LEAD MANAGEMENT UTILITIES
# ---------------------------------------------------------

def get_available_reps(session):
    """Get list of available reps from existing leads."""
    reps = session.query(Lead.assigned_rep).filter(
        Lead.assigned_rep.isnot(None),
        Lead.assigned_rep != ""
    ).distinct().all()
    return [rep[0] for rep in reps] if reps else []


def auto_assign_lead_evenly(session, industry=None):
    """
    Auto-assign lead evenly across all reps.
    Returns the rep name with the fewest leads.
    """
    # Get all reps (you might want to configure this separately)
    all_reps = get_available_reps(session)
    
    # If no reps exist, return None (manual assignment needed)
    if not all_reps:
        return None
    
    # Count leads per rep
    rep_counts = {}
    for rep in all_reps:
        count = session.query(Lead).filter_by(assigned_rep=rep).count()
        rep_counts[rep] = count
    
    # Return rep with fewest leads
    return min(rep_counts.items(), key=lambda x: x[1])[0]


def auto_assign_lead_by_specialty(session, industry, rep_specialties=None):
    """
    Auto-assign lead based on rep specialty/industry.
    rep_specialties: dict mapping rep names to list of industries they specialize in
    Example: {'John': ['Technology', 'SaaS'], 'Jane': ['Healthcare', 'Finance']}
    """
    if not rep_specialties:
        # Fallback to even distribution if no specialties defined
        return auto_assign_lead_evenly(session, industry)
    
    # Find reps that specialize in this industry
    matching_reps = []
    for rep, specialties in rep_specialties.items():
        if industry and industry.lower() in [s.lower() for s in specialties]:
            matching_reps.append(rep)
    
    if matching_reps:
        # Among matching reps, pick the one with fewest leads
        rep_counts = {}
        for rep in matching_reps:
            count = session.query(Lead).filter_by(assigned_rep=rep).count()
            rep_counts[rep] = count
        return min(rep_counts.items(), key=lambda x: x[1])[0]
    else:
        # No match found, fall back to even distribution
        return auto_assign_lead_evenly(session, industry)


# ---------------------------------------------------------
# TEMPLATE BASE
# ---------------------------------------------------------

BASE_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Katana Outreach Engine - {{ title }}</title>
    <style>
        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }
        
        body {
            font-family: system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: linear-gradient(135deg, #4d645a 0%, #beab9a 100%);
            background-attachment: fixed;
            min-height: 100vh;
            padding: 0;
            color: #111111;
            line-height: 1.6;
        }
        
        .container {
            max-width: 1400px;
            margin: 0 auto;
            padding: 20px;
        }
        
        .header {
            background: rgba(246, 243, 239, 0.98);
            backdrop-filter: blur(20px);
            padding: 0;
            margin-bottom: 0;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.08);
            position: sticky;
            top: 0;
            z-index: 1000;
            border-bottom: 2px solid rgba(18, 44, 33, 0.12);
        }
        
        .header-content {
            max-width: 1400px;
            margin: 0 auto;
            padding: 0;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        
        .logo {
            font-size: 22px;
            font-weight: 700;
            font-family: "Georgia", "Times New Roman", serif;
            background: linear-gradient(135deg, #122c21 0%, #4d645a 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            background-clip: text;
            padding: 20px 30px;
            text-decoration: none;
            display: block;
        }
        
        .nav-main {
            display: flex;
            align-items: center;
            gap: 0;
        }
        
        .nav-item {
            position: relative;
        }
        
        .nav-link {
            display: block;
            padding: 20px 20px;
            color: #4a5568;
            text-decoration: none;
            font-weight: 500;
            font-size: 14px;
            transition: all 0.3s ease;
            border-bottom: 3px solid transparent;
        }
        
        .nav-link:hover {
            background: rgba(18, 44, 33, 0.08);
            color: #122c21;
            border-bottom-color: #122c21;
        }
        
        .nav-link.active {
            color: #122c21;
            border-bottom-color: #122c21;
            background: rgba(18, 44, 33, 0.12);
        }
        
        .nav-dropdown {
            position: relative;
        }
        
        .nav-dropdown-content {
            display: none;
            position: absolute;
            top: 100%;
            left: 0;
            background: white;
            min-width: 200px;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.15);
            border-radius: 8px;
            padding: 8px 0;
            margin-top: 5px;
            z-index: 1001;
        }
        
        .nav-dropdown:hover .nav-dropdown-content {
            display: block;
        }
        
        .nav-dropdown-link {
            display: block;
            padding: 12px 20px;
            color: #4a5568;
            text-decoration: none;
            font-size: 14px;
            transition: all 0.2s ease;
        }
        
        .nav-dropdown-link:hover {
            background: rgba(102, 126, 234, 0.1);
            color: #667eea;
            padding-left: 25px;
        }
        
        .nav-buttons {
            display: flex;
            gap: 8px;
            padding: 15px 30px;
            align-items: center;
        }
        
        .nav-btn {
            padding: 8px 16px;
            font-size: 13px;
            border-radius: 6px;
            text-decoration: none;
            font-weight: 500;
            transition: all 0.3s ease;
            white-space: nowrap;
        }
        
        .nav-btn-primary {
            background: linear-gradient(120deg, #122c21 0%, #1c362b 100%);
            color: #f8f5f0;
            box-shadow: 0 2px 8px rgba(18, 44, 33, 0.2);
        }
        
        .nav-btn-primary:hover {
            transform: translateY(-1px);
            box-shadow: 0 4px 12px rgba(18, 44, 33, 0.3);
        }
        
        .nav-btn-success {
            background: linear-gradient(135deg, #48bb78 0%, #38a169 100%);
            color: white;
            box-shadow: 0 2px 8px rgba(72, 187, 120, 0.3);
        }
        
        .nav-btn-success:hover {
            transform: translateY(-1px);
            box-shadow: 0 4px 12px rgba(72, 187, 120, 0.4);
        }
        
        .mobile-menu-toggle {
            display: none;
            padding: 15px 20px;
            background: none;
            border: none;
            font-size: 24px;
            cursor: pointer;
            color: #4a5568;
        }
        
        .card {
            background: rgba(246, 243, 239, 0.98);
            padding: 30px;
            border-radius: 16px;
            margin-bottom: 25px;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.08);
            border: 1px solid rgba(18, 44, 33, 0.06);
            transition: transform 0.2s, box-shadow 0.2s;
        }
        
        .card:hover {
            transform: translateY(-2px);
            box-shadow: 0 12px 32px rgba(0, 0, 0, 0.15);
        }
        
        .card h2, .card h3, .card h4 {
            color: #2d3748;
            margin-bottom: 20px;
            font-weight: 600;
        }
        
        .card h2 {
            font-size: 28px;
            border-bottom: 3px solid #122c21;
            padding-bottom: 10px;
            font-family: "Georgia", "Times New Roman", serif;
            color: #122c21;
        }
        
        .card h3 {
            font-size: 22px;
            color: #4a5568;
        }
        
        .card h4 {
            font-size: 18px;
            color: #718096;
        }
        
        .btn {
            display: inline-block;
            padding: 12px 24px;
            background: linear-gradient(120deg, #122c21 0%, #1c362b 100%);
            color: #f8f5f0;
            border-radius: 8px;
            text-decoration: none;
            font-weight: 500;
            font-size: 14px;
            transition: all 0.3s ease;
            border: none;
            cursor: pointer;
            box-shadow: 0 4px 6px rgba(18, 44, 33, 0.2);
        }
        
        .btn:hover {
            transform: translateY(-2px);
            box-shadow: 0 6px 12px rgba(18, 44, 33, 0.3);
            background: linear-gradient(120deg, #1c362b 0%, #122c21 100%);
        }
        
        .btn:active {
            transform: translateY(0);
        }
        
        .btn-secondary {
            background: #718096;
            box-shadow: 0 4px 6px rgba(113, 128, 150, 0.3);
        }
        
        .btn-secondary:hover {
            background: #4a5568;
            box-shadow: 0 6px 12px rgba(113, 128, 150, 0.4);
        }
        
        .btn-success {
            background: linear-gradient(135deg, #48bb78 0%, #38a169 100%);
            box-shadow: 0 4px 6px rgba(72, 187, 120, 0.3);
        }
        
        .btn-success:hover {
            background: linear-gradient(135deg, #38a169 0%, #48bb78 100%);
            box-shadow: 0 6px 12px rgba(72, 187, 120, 0.4);
        }
        
        .btn-danger {
            background: linear-gradient(135deg, #f56565 0%, #e53e3e 100%);
            box-shadow: 0 4px 6px rgba(245, 101, 101, 0.3);
        }
        
        .btn-danger:hover {
            background: linear-gradient(135deg, #e53e3e 0%, #f56565 100%);
            box-shadow: 0 6px 12px rgba(245, 101, 101, 0.4);
        }
        
        table {
            width: 100%;
            border-collapse: separate;
            border-spacing: 0;
            background: white;
            border-radius: 12px;
            overflow: hidden;
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.08);
        }
        
        th {
            background: linear-gradient(135deg, #122c21 0%, #1c362b 100%);
            color: #f8f5f0;
            padding: 16px;
            text-align: left;
            font-weight: 600;
            font-size: 14px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }
        
        td {
            padding: 14px 16px;
            border-bottom: 1px solid #e2e8f0;
        }
        
        tr:last-child td {
            border-bottom: none;
        }
        
        tr:hover {
            background: #f7fafc;
        }
        
        .alert-behind {
            background: linear-gradient(135deg, #fed7d7 0%, #fc8181 100%);
            border-left: 4px solid #e53e3e;
            padding: 16px 20px;
            margin: 15px 0;
            border-radius: 8px;
            color: #742a2a;
            font-weight: 500;
            box-shadow: 0 2px 8px rgba(229, 62, 62, 0.2);
        }
        
        .alert-on-pace {
            background: linear-gradient(135deg, #c6f6d5 0%, #68d391 100%);
            border-left: 4px solid #38a169;
            padding: 16px 20px;
            margin: 15px 0;
            border-radius: 8px;
            color: #22543d;
            font-weight: 500;
            box-shadow: 0 2px 8px rgba(56, 161, 105, 0.2);
        }
        
        .alert-ahead {
            background: linear-gradient(135deg, #bee3f8 0%, #63b3ed 100%);
            border-left: 4px solid #3182ce;
            padding: 16px 20px;
            margin: 15px 0;
            border-radius: 8px;
            color: #2c5282;
            font-weight: 500;
            box-shadow: 0 2px 8px rgba(49, 130, 206, 0.2);
        }
        
        .stat-row {
            display: flex;
            justify-content: space-between;
            padding: 12px 0;
            border-bottom: 1px solid #e2e8f0;
            align-items: center;
        }
        
        .stat-row:last-child {
            border-bottom: none;
        }
        
        .stat-label {
            font-weight: 600;
            color: #4a5568;
        }
        
        .stat-value {
            color: #2d3748;
            font-weight: 500;
            font-size: 16px;
        }
        
        .pacing-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
            gap: 20px;
            margin-top: 20px;
        }
        
        .pacing-box {
            background: linear-gradient(135deg, #f7fafc 0%, #edf2f7 100%);
            padding: 20px;
            border-radius: 12px;
            border: 1px solid #e2e8f0;
        }
        
        input[type='text'], input[type='email'], input[type='tel'], 
        input[type='number'], input[type='url'], input[type='datetime-local'],
        select, textarea {
            width: 100%;
            padding: 12px;
            border: 2px solid #e2e8f0;
            border-radius: 8px;
            font-size: 14px;
            transition: all 0.3s ease;
            font-family: inherit;
        }
        
        input:focus, select:focus, textarea:focus {
            outline: none;
            border-color: #122c21;
            box-shadow: 0 0 0 3px rgba(18, 44, 33, 0.1);
        }
        
        textarea {
            resize: vertical;
            min-height: 100px;
        }
        
        .tag {
            display: inline-block;
            background: linear-gradient(135deg, #e2e8f0 0%, #cbd5e0 100%);
            padding: 4px 12px;
            border-radius: 20px;
            font-size: 12px;
            margin: 2px;
            font-weight: 500;
            color: #4a5568;
        }
        
        .status-badge {
            padding: 6px 12px;
            border-radius: 6px;
            font-size: 12px;
            font-weight: 600;
            display: inline-block;
        }
        
        .status-not-contacted {
            background: #edf2f7;
            color: #4a5568;
        }
        
        .status-attempted {
            background: #fef5e7;
            color: #c05621;
        }
        
        .status-connected {
            background: #ebf8ff;
            color: #2c5282;
        }
        
        .status-follow-up {
            background: #fefcbf;
            color: #744210;
        }
        
        .status-qualified {
            background: #c6f6d5;
            color: #22543d;
        }
        
        .status-not-interested {
            background: #fed7d7;
            color: #742a2a;
        }
        
        .status-converted {
            background: #9ae6b4;
            color: #1a365d;
        }
        
        .page-title {
            color: white;
            font-size: 32px;
            font-weight: 700;
            margin-bottom: 30px;
            text-shadow: 0 2px 4px rgba(0, 0, 0, 0.2);
        }
        
        .filter-box {
            background: rgba(255, 255, 255, 0.95);
            padding: 20px;
            border-radius: 12px;
            margin-bottom: 20px;
            box-shadow: 0 4px 6px rgba(0, 0, 0, 0.1);
        }
        
        label {
            display: block;
            margin-bottom: 8px;
            font-weight: 600;
            color: #4a5568;
            font-size: 14px;
        }
        
        .badge {
            display: inline-block;
            padding: 4px 10px;
            border-radius: 12px;
            font-size: 12px;
            font-weight: 600;
        }
        
        .badge-primary {
            background: #122c21;
            color: #f8f5f0;
        }
        
        .badge-success {
            background: #48bb78;
            color: white;
        }
        
        .badge-warning {
            background: #ed8936;
            color: white;
        }
        
        .badge-danger {
            background: #f56565;
            color: white;
        }
        
        @media (max-width: 1024px) {
            .nav-main {
                display: none;
                position: absolute;
                top: 100%;
                left: 0;
                right: 0;
                background: white;
                flex-direction: column;
                box-shadow: 0 4px 20px rgba(0, 0, 0, 0.1);
                border-top: 1px solid rgba(102, 126, 234, 0.2);
            }
            
            .nav-main.show {
                display: flex;
            }
            
            .nav-link {
                padding: 15px 30px;
                border-bottom: 1px solid #e2e8f0;
                border-left: none;
            }
            
            .nav-dropdown-content {
                position: static;
                box-shadow: none;
                border-radius: 0;
                margin-top: 0;
                padding: 0;
                background: #f7fafc;
            }
            
            .nav-dropdown-link {
                padding: 12px 50px;
            }
            
            .mobile-menu-toggle {
                display: block;
            }
            
            .nav-buttons {
                padding: 15px 20px;
            }
        }
        
        @media (max-width: 768px) {
            .container {
                padding: 10px;
            }
            
            .card {
                padding: 20px;
            }
            
            .pacing-grid {
                grid-template-columns: 1fr;
            }
            
            .nav-buttons {
                flex-direction: column;
                gap: 8px;
            }
            
            .nav-btn {
                width: 100%;
                text-align: center;
            }
            
            .btn {
                width: 100%;
                text-align: center;
            }
        }
    </style>
</head>
<body>
    <div class="header">
        <div class="header-content">
            <a href="/hub" class="logo" style="font-size: 11px; opacity: 0.7; margin-right: 20px; text-decoration: none; color: #4a5568;">← Hub</a>
            <a href="/outreach" class="logo">Katana Outreach Engine</a>
            <nav class="nav-main">
                <a href="/" class="nav-link">Dashboard</a>
                <div class="nav-dropdown">
                    <a href="/workflow" class="nav-link">Workflow</a>
                    <div class="nav-dropdown-content">
                        <a href="/workflow" class="nav-dropdown-link">Daily Workflow</a>
                        <a href="/dialer" class="nav-dropdown-link">Sales Dialer</a>
                    </div>
                </div>
                <a href="/performance" class="nav-link">Performance</a>
                <a href="/sequences" class="nav-link">Sequences</a>
                <div class="nav-dropdown">
                    <a href="/activities" class="nav-link">Activities</a>
                    <div class="nav-dropdown-content">
                        <a href="/activities" class="nav-dropdown-link">View All Activities</a>
                        <a href="/reminders" class="nav-dropdown-link">Follow-up Reminders</a>
                        <a href="/automation/check" class="nav-dropdown-link">Check Automation</a>
                    </div>
                </div>
                <div class="nav-dropdown">
                    <a href="/emails/pending" class="nav-link">📧 Emails</a>
                    <div class="nav-dropdown-content">
                        <a href="/emails/pending" class="nav-dropdown-link">Pending Review</a>
                        <a href="/templates" class="nav-dropdown-link">Templates</a>
                    </div>
                </div>
                <a href="/config" class="nav-link">Settings</a>
            </nav>
            <div style="flex:1; max-width:400px; margin:0 20px;">
                <form method="GET" action="/search" style="display:flex; gap:5px;">
                    <input type="text" name="q" placeholder="Quick search leads..." 
                           style="flex:1; padding:10px 15px; border:2px solid #e2e8f0; border-radius:6px; font-size:14px;"
                           value="{{ request.args.get('q', '') }}">
                    <button type="submit" class="nav-btn nav-btn-primary" style="padding:10px 20px;">🔍</button>
                </form>
            </div>
            <div class="nav-buttons">
                <a href="/new" class="nav-btn nav-btn-primary">+ Add Lead</a>
                <a href="/bulk-import" class="nav-btn nav-btn-primary" style="background:#ed8936;">📥 Import</a>
                <a href="/dialer" class="nav-btn nav-btn-success">Dialer</a>
            </div>
            <button class="mobile-menu-toggle" onclick="toggleMobileMenu()">☰</button>
        </div>
    </div>
    
    <script>
        function toggleMobileMenu() {
            const nav = document.querySelector('.nav-main');
            nav.classList.toggle('show');
        }
        
        // Highlight active nav item
        const currentPath = window.location.pathname;
        document.querySelectorAll('.nav-link').forEach(link => {
            const href = link.getAttribute('href');
            if (href === currentPath || (currentPath.startsWith(href) && href !== '/')) {
                link.classList.add('active');
            }
        });
        
        // Close mobile menu when clicking outside
        document.addEventListener('click', function(event) {
            const nav = document.querySelector('.nav-main');
            const toggle = document.querySelector('.mobile-menu-toggle');
            if (nav && toggle && !nav.contains(event.target) && !toggle.contains(event.target)) {
                nav.classList.remove('show');
            }
        });
        
        // Global keyboard shortcuts
        document.addEventListener('keydown', function(e) {
            // Don't trigger shortcuts when typing in inputs/textarea
            if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA' || e.target.isContentEditable) {
                return;
            }
            
            // Ctrl/Cmd + K: Quick search
            if ((e.ctrlKey || e.metaKey) && e.key === 'k') {
                e.preventDefault();
                const searchInput = document.querySelector('input[name="q"]');
                if (searchInput) {
                    searchInput.focus();
                    searchInput.select();
                }
            }
            
            // Ctrl/Cmd + N: New lead
            if ((e.ctrlKey || e.metaKey) && e.key === 'n') {
                e.preventDefault();
                window.location.href = '/new';
            }
            
            // Ctrl/Cmd + D: Dialer
            if ((e.ctrlKey || e.metaKey) && e.key === 'd') {
                e.preventDefault();
                window.location.href = '/dialer';
            }
            
            // Ctrl/Cmd + W: Workflow
            if ((e.ctrlKey || e.metaKey) && e.key === 'w') {
                e.preventDefault();
                window.location.href = '/workflow';
            }
        });
    </script>
    
    <div class="container">
        <h1 class="page-title">{{ title }}</h1>
        
        {% with messages = get_flashed_messages(with_categories=true) %}
            {% if messages %}
                <div style="margin-bottom: 20px;">
                    {% for category, message in messages %}
                        <div class="alert-{{ category if category != 'error' else 'behind' }}" style="padding: 12px 20px; border-radius: 8px; margin-bottom: 10px;">
                            {{ message }}
                        </div>
                    {% endfor %}
                </div>
            {% endif %}
        {% endwith %}
        
        <div>
            {{ body|safe }}
        </div>
    </div>
</body>
</html>
"""


# ---------------------------------------------------------
# ROUTES
# ---------------------------------------------------------

@app.route("/")
def dashboard():
    # Get filter parameters
    filter_rep = request.args.get('rep', '')
    filter_status = request.args.get('status', '')
    filter_industry = request.args.get('industry', '')
    filter_timeframe = request.args.get('timeframe', '')
    
    # Start with all leads
    leads_query = session.query(Lead)
    
    # Apply filters
    if filter_rep:
        leads_query = leads_query.filter(Lead.assigned_rep == filter_rep)
    if filter_status:
        leads_query = leads_query.filter(Lead.status == filter_status)
    if filter_industry:
        leads_query = leads_query.filter(Lead.industry == filter_industry)
    if filter_timeframe:
        now = datetime.utcnow()
        if filter_timeframe == 'today':
            start = datetime.combine(date.today(), datetime.min.time())
            leads_query = leads_query.filter(Lead.last_activity >= start)
        elif filter_timeframe == 'week':
            days_since_monday = now.weekday()
            start = datetime.combine((date.today() - timedelta(days=days_since_monday)), datetime.min.time())
            leads_query = leads_query.filter(Lead.last_activity >= start)
        elif filter_timeframe == 'month':
            start = datetime(now.year, now.month, 1)
            leads_query = leads_query.filter(Lead.last_activity >= start)
    
    # Pagination
    page, per_page = get_pagination_params(request, default_per_page=50)
    total_leads = leads_query.count()
    total_pages = (total_leads + per_page - 1) // per_page if total_leads > 0 else 1
    page = min(page, total_pages) if total_pages > 0 else 1
    
    leads = leads_query.order_by(Lead.last_activity.desc()).offset((page - 1) * per_page).limit(per_page).all()

    # Get pacing stats for different periods
    daily_completed, daily_target, daily_status = pacing_calc.get_current_period_stats(session, 'day')
    weekly_completed, weekly_target, weekly_status = pacing_calc.get_current_period_stats(session, 'week')
    monthly_completed, monthly_target, monthly_status = pacing_calc.get_current_period_stats(session, 'month')
    yearly_completed, yearly_target, yearly_status = pacing_calc.get_current_period_stats(session, 'year')
    
    total_logs = session.query(Log).count()
    
    # Determine alert class
    def get_alert_class(status):
        if status == 'behind':
            return 'alert-behind'
        elif status == 'ahead':
            return 'alert-ahead'
        else:
            return 'alert-on-pace'
    
    daily_alert_class = get_alert_class(daily_status[0])
    weekly_alert_class = get_alert_class(weekly_status[0])
    monthly_alert_class = get_alert_class(monthly_status[0])
    yearly_alert_class = get_alert_class(yearly_status[0])

    # Get unique values for filters
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    industries = sorted(list(set(lead.industry for lead in all_leads if lead.industry)))
    statuses = Lead.STATUS_OPTIONS
    
    # Calculate unique businesses contacted
    unique_businesses = len(set(log.lead_id for log in session.query(Log).all()))
    
    # Format today's date
    today_str = date.today().strftime("%Y-%m-%d")
    
    # Calculate progress percentage for visual display
    yearly_progress = (yearly_completed / yearly_target * 100) if yearly_target > 0 else 0
    daily_progress = (daily_completed / daily_target * 100) if daily_target > 0 else 0
    weekly_progress = (weekly_completed / weekly_target * 100) if weekly_target > 0 else 0
    
    # Extract pacing_calc values to local variables for f-string interpolation
    pacing_team_daily = pacing_calc.team_daily
    pacing_team_monthly = pacing_calc.team_monthly
    pacing_team_weekly = pacing_calc.team_weekly
    pacing_total_target = pacing_calc.total_target
    pacing_team_size = pacing_calc.team_size
    pacing_per_person_yearly = pacing_calc.per_person_yearly
    pacing_per_person_monthly = pacing_calc.per_person_monthly
    pacing_per_person_weekly = pacing_calc.per_person_weekly
    pacing_per_person_daily = pacing_calc.per_person_daily
    pacing_touchpoints_per_business = pacing_calc.touchpoints_per_business
    pacing_total_touchpoints = pacing_calc.total_touchpoints
    yearly_remaining = yearly_target - yearly_completed
    progress_width = min(100, yearly_progress)
    
    # Extract status message values to avoid list index access in f-strings
    daily_status_msg = daily_status[1] if len(daily_status) > 1 else ''
    weekly_status_msg = weekly_status[1] if len(weekly_status) > 1 else ''
    monthly_status_msg = monthly_status[1] if len(monthly_status) > 1 else ''
    
    # Calculate progress widths for status cards
    daily_progress_width = min(100, daily_progress)
    weekly_progress_width = min(100, weekly_progress)
    monthly_progress_width = min(100, (monthly_completed / monthly_target * 100) if monthly_target > 0 else 0)
    
    # Get smart queue - prioritized next actions
    smart_queue = get_smart_queue(session, limit=10)
    
    body = f"""
    <div style='margin-bottom:20px; display:flex; gap:10px; flex-wrap:wrap;'>
        <a class='btn' href='/new'>+ Add Lead</a>
        <a class='btn' href='/workflow' style='background:#007bff;'>📋 Daily Workflow</a>
        <a class='btn' href='/dialer' style='background:#28a745;'>📞 Sales Dialer</a>
        <a class='btn' href='/performance' style='background:#667eea;'>📊 Performance Dashboard</a>
        <a class='btn' href='#smart-queue' style='background:#ff6b6b;'>🎯 Smart Queue ({len(smart_queue)})</a>
    </div>
    
    <!-- SMART QUEUE - PRIORITIZED ACTIONS -->
    <div class='card' id='smart-queue' style='background:linear-gradient(135deg, #ff6b6b 0%, #ee5a6f 100%); color:white; margin-bottom:25px;'>
        <h3 style='color:white; margin-top:0;'>🎯 Smart Queue - Next Best Actions</h3>
        <p style='opacity:0.9;'>Prioritized list of what to do next to reach your 7,000 goal</p>
        <div style='display:grid; grid-template-columns:repeat(auto-fit, minmax(300px, 1fr)); gap:15px; margin-top:20px;'>
    """
    
    if smart_queue:
        for i, item in enumerate(smart_queue[:6], 1):  # Show top 6
            priority_color = "#ff4757" if item['priority'] == 'high' else "#ffa502" if item['priority'] == 'medium' else "#5f27cd"
            # Extract values to avoid nested dictionary access in f-strings
            lead = item['lead']
            lead_id = lead.id
            lead_name = lead.business_name or 'Unknown'
            lead_reason = item['reason']
            lead_priority = item['priority'].upper()
            lead_rep = lead.assigned_rep or ""
            lead_phone = lead.phone
            lead_email = lead.email
            
            # Build conditional buttons separately to avoid nested f-strings
            call_button = f'<a href="/dialer?rep={lead_rep}&lead_id={lead_id}" class="btn" style="padding:6px 12px; font-size:12px; background:#28a745;">📞 Call</a>' if lead_phone else ''
            email_button = f'<a href="/lead/{lead_id}#email-section" class="btn" style="padding:6px 12px; font-size:12px; background:#667eea;">📧 Email</a>' if lead_email else ''
            
            body += f"""
            <div style='background:rgba(255,255,255,0.15); border-radius:12px; padding:15px; border-left:4px solid {priority_color};'>
                <div style='display:flex; justify-content:space-between; align-items:start; margin-bottom:10px;'>
                    <div>
                        <div style='font-size:18px; font-weight:700;'>{lead_name}</div>
                        <div style='font-size:12px; opacity:0.8; margin-top:5px;'>{lead_reason}</div>
                    </div>
                    <span style='background:{priority_color}; padding:4px 8px; border-radius:4px; font-size:11px; font-weight:600;'>{lead_priority}</span>
                </div>
                <div style='display:flex; gap:8px; margin-top:10px;'>
                    <a href='/lead/{lead_id}' class='btn' style='padding:6px 12px; font-size:12px; background:rgba(255,255,255,0.2); border:1px solid rgba(255,255,255,0.3);'>View</a>
                    {call_button}
                    {email_button}
                </div>
            </div>
            """
    else:
        body += "<div style='grid-column:1/-1; text-align:center; padding:20px; opacity:0.8;'>No prioritized actions at this time.</div>"
    
    body += """
        </div>
        <div style='margin-top:20px; text-align:center;'>
            <a href='/workflow' class='btn' style='background:rgba(255,255,255,0.2); border:1px solid rgba(255,255,255,0.3);'>View Full Workflow →</a>
        </div>
    </div>
    
    <!-- BIG PROGRESS CARD -->
    <div class='card' style='background:linear-gradient(135deg, #4d645a 0%, #beab9a 100%); color:#111111; margin-bottom:25px;'>
        <h2 style='color:#122c21; margin-top:0; font-family:"Georgia", "Times New Roman", serif;'>🎯 Year 1 Goal: 7,000 Businesses</h2>
        <div style='background:rgba(255,255,255,0.2); border-radius:12px; padding:20px; margin:20px 0;'>
            <div style='display:flex; justify-content:space-between; align-items:center; margin-bottom:10px;'>
                <span style='font-size:18px; font-weight:600;'>Progress: {yearly_completed:,} / {yearly_target:,}</span>
                <span style='font-size:24px; font-weight:700;'>{yearly_progress:.1f}%</span>
            </div>
            <div style='background:rgba(255,255,255,0.3); height:40px; border-radius:20px; overflow:hidden; position:relative;'>
                <div style='background:linear-gradient(90deg, #48bb78 0%, #38a169 100%); height:100%; width:{progress_width}%; display:flex; align-items:center; justify-content:center; color:white; font-weight:bold; transition:width 0.5s ease;'>
                    {yearly_progress:.1f}%
                </div>
            </div>
            <p style='margin-top:15px; font-size:14px; opacity:0.9;'>
                <b>Remaining:</b> {yearly_remaining:,} businesses | 
                <b>Daily Target:</b> {pacing_team_daily:.1f} | 
                <b>Today's Progress:</b> {daily_completed:.0f} ({daily_progress:.1f}%)
            </p>
        </div>
    </div>
    
    <div class='card'>
        <h3>📊 Pacing Calculator & Alerts</h3>
        
        <div class='pacing-grid'>
            <div class='pacing-box'>
                <h4>Team Targets (Total: {pacing_total_target} businesses/year)</h4>
                <div class='stat-row'>
                    <span class='stat-label'>Monthly Target:</span>
                    <span class='stat-value'>{pacing_team_monthly:.1f}</span>
                </div>
                <div class='stat-row'>
                    <span class='stat-label'>Weekly Target:</span>
                    <span class='stat-value'>{pacing_team_weekly:.1f}</span>
                </div>
                <div class='stat-row'>
                    <span class='stat-label'>Daily Target:</span>
                    <span class='stat-value'>{pacing_team_daily:.1f}</span>
                </div>
            </div>
            
            <div class='pacing-box'>
                <h4>Per-Person Targets ({pacing_team_size} reps)</h4>
                <div class='stat-row'>
                    <span class='stat-label'>Yearly:</span>
                    <span class='stat-value'>{pacing_per_person_yearly:.0f} businesses</span>
                </div>
                <div class='stat-row'>
                    <span class='stat-label'>Monthly:</span>
                    <span class='stat-value'>{pacing_per_person_monthly:.1f}</span>
                </div>
                <div class='stat-row'>
                    <span class='stat-label'>Weekly:</span>
                    <span class='stat-value'>{pacing_per_person_weekly:.1f}</span>
                </div>
                <div class='stat-row'>
                    <span class='stat-label'>Daily:</span>
                    <span class='stat-value'>{pacing_per_person_daily:.1f}</span>
                </div>
            </div>
        </div>
        
        <div style='margin-top:20px;'>
            <p><b>Touchpoints per Business:</b> {pacing_touchpoints_per_business} (Call, Email, Follow-up)</p>
            <p><b>Total Touchpoints Needed:</b> {pacing_total_touchpoints:.0f}</p>
        </div>
    </div>

    <div class='card'>
        <h3>🚨 Current Status & Alerts</h3>
        
        <div style='display:grid; grid-template-columns:repeat(auto-fit, minmax(250px, 1fr)); gap:15px;'>
            <div class='{daily_alert_class}' style='padding:20px;'>
                <div style='font-size:32px; font-weight:700; margin-bottom:10px;'>{daily_completed:.0f}</div>
                <div style='font-size:14px; opacity:0.9;'>Today ({today_str})</div>
                <div style='margin-top:10px; font-size:12px;'>Target: {daily_target:.1f} | {daily_status_msg}</div>
                <div style='background:rgba(0,0,0,0.1); height:8px; border-radius:4px; margin-top:10px; overflow:hidden;'>
                    <div style='background:white; height:100%; width:{daily_progress_width}%;'></div>
                </div>
            </div>
            
            <div class='{weekly_alert_class}' style='padding:20px;'>
                <div style='font-size:32px; font-weight:700; margin-bottom:10px;'>{weekly_completed:.0f}</div>
                <div style='font-size:14px; opacity:0.9;'>This Week</div>
                <div style='margin-top:10px; font-size:12px;'>Target: {weekly_target:.1f} | {weekly_status_msg}</div>
                <div style='background:rgba(0,0,0,0.1); height:8px; border-radius:4px; margin-top:10px; overflow:hidden;'>
                    <div style='background:white; height:100%; width:{weekly_progress_width}%;'></div>
                </div>
            </div>
            
            <div class='{monthly_alert_class}' style='padding:20px;'>
                <div style='font-size:32px; font-weight:700; margin-bottom:10px;'>{monthly_completed:.0f}</div>
                <div style='font-size:14px; opacity:0.9;'>This Month</div>
                <div style='margin-top:10px; font-size:12px;'>Target: {monthly_target:.1f} | {monthly_status_msg}</div>
                <div style='background:rgba(0,0,0,0.1); height:8px; border-radius:4px; margin-top:10px; overflow:hidden;'>
                    <div style='background:white; height:100%; width:{monthly_progress_width}%;'></div>
                </div>
            </div>
        </div>
    </div>

    <div class='card'>
        <h3>Team Progress Summary</h3>
        <p><b>Total Logged Activities:</b> {total_logs}</p>
        <p><b>Total Businesses Contacted:</b> {unique_businesses}</p>
    </div>
    
    <div class='card'>
        <h3>👥 Per-Rep Status (Today)</h3>
    """
    
    if reps:
        body += "<table><tr><th>Rep</th><th>Completed</th><th>Target</th><th>Status</th><th>%</th></tr>"
        for rep in reps:
            rep_daily_completed, rep_daily_target, rep_daily_status = pacing_calc.get_per_person_stats(session, rep, 'day')
            rep_alert_class = get_alert_class(rep_daily_status[0])
            # Extract status values to avoid list index access in f-strings
            rep_status_msg = rep_daily_status[1] if len(rep_daily_status) > 1 else ''
            rep_status_pct = rep_daily_status[2] if len(rep_daily_status) > 2 else 0.0
            body += f"""
            <tr>
                <td><b>{rep}</b></td>
                <td>{rep_daily_completed:.0f}</td>
                <td>{rep_daily_target:.1f}</td>
                <td><span class='{rep_alert_class}' style='padding:5px 10px; border-radius:4px; display:inline-block;'>{rep_status_msg}</span></td>
                <td>{rep_status_pct:.1f}%</td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No reps assigned yet. Add leads and assign reps to see individual status.</p>"
    
    body += """
    </div>

    <div class='card'>
        <h3>📋 Leads Database</h3>
        
        <div style='background:#f5f5f5; padding:15px; border-radius:8px; margin-bottom:15px;'>
            <div style='display:flex; justify-content:space-between; align-items:center; margin-bottom:15px;'>
                <h4 style='margin:0;'>Filters & Quick Actions</h4>
                <div style='display:flex; gap:8px; flex-wrap:wrap;'>
                    <a href='/?status=Not Contacted' class='btn' style='padding:6px 12px; font-size:12px; background:#ed8936;'>Not Contacted</a>
                    <a href='/?status=Attempted' class='btn' style='padding:6px 12px; font-size:12px; background:#f6ad55;'>Attempted</a>
                    <a href='/?status=Follow-up Needed' class='btn' style='padding:6px 12px; font-size:12px; background:#fef5e7; color:#744210;'>Follow-up</a>
                    <a href='/?status=Qualified Lead' class='btn' style='padding:6px 12px; font-size:12px; background:#48bb78;'>Qualified</a>
                    <a href='/?timeframe=today' class='btn' style='padding:6px 12px; font-size:12px; background:#4299e1;'>Today</a>
                </div>
            </div>
            <form method='GET' style='display:grid; grid-template-columns:repeat(4, 1fr); gap:10px; align-items:end;'>
                <div>
                    <label><b>Rep:</b></label><br>
                    <select name='rep' style='width:100%; padding:5px;'>
                        <option value=''>All Reps</option>
    """
    
    for rep in reps:
        selected = 'selected' if filter_rep == rep else ''
        body += f"<option value='{rep}' {selected}>{rep}</option>"
    
    body += """
                    </select>
                </div>
                <div>
                    <label><b>Status:</b></label><br>
                    <select name='status' style='width:100%; padding:5px;'>
                        <option value=''>All Statuses</option>
    """
    
    for status in statuses:
        selected = 'selected' if filter_status == status else ''
        body += f"<option value='{status}' {selected}>{status}</option>"
    
    body += """
                    </select>
                </div>
                <div>
                    <label><b>Industry:</b></label><br>
                    <select name='industry' style='width:100%; padding:5px;'>
                        <option value=''>All Industries</option>
    """
    
    for industry in industries:
        selected = 'selected' if filter_industry == industry else ''
        body += f"<option value='{industry}' {selected}>{industry}</option>"
    
    # Extract values for timeframe filter
    today_selected = 'selected' if filter_timeframe == 'today' else ''
    week_selected = 'selected' if filter_timeframe == 'week' else ''
    month_selected = 'selected' if filter_timeframe == 'month' else ''
    
    # Extract values for display
    leads_count = len(leads)
    
    body += f"""
                    </select>
                </div>
                <div>
                    <label><b>Timeframe:</b></label><br>
                    <select name='timeframe' style='width:100%; padding:5px;'>
                        <option value=''>All Time</option>
                        <option value='today' {today_selected}>Today</option>
                        <option value='week' {week_selected}>This Week</option>
                        <option value='month' {month_selected}>This Month</option>
                    </select>
                </div>
                <div style='grid-column:span 4;'>
                    <button class='btn' type='submit'>Apply Filters</button>
                    <a class='btn' href='/' style='margin-left:10px; background:#666;'>Clear</a>
                    <span style='margin-left:15px;'><b>Showing {leads_count} of {total_leads} leads (Page {page} of {total_pages})</b></span>
                </div>
            </form>
        </div>
        
        <div style='margin-bottom:15px; display:flex; gap:10px; align-items:center;'>
            <button onclick='selectAll()' class='btn' style='padding:8px 16px; font-size:13px;'>Select All</button>
            <button onclick='selectNone()' class='btn btn-secondary' style='padding:8px 16px; font-size:13px;'>Clear</button>
            <span id='selected-count' style='margin-left:10px; font-weight:600; color:#667eea;'>0 selected</span>
            <div style='margin-left:auto; display:flex; gap:8px;'>
                <select id='bulk-status' style='padding:8px; border-radius:6px; border:2px solid #e2e8f0;'>
                    <option value=''>Bulk Status Update</option>
    """
    
    for status in Lead.STATUS_OPTIONS:
        body += f"<option value='{status}'>{status}</option>"
    
    body += """
                </select>
                <select id='bulk-rep' style='padding:8px; border-radius:6px; border:2px solid #e2e8f0;'>
                    <option value=''>Bulk Assign Rep</option>
    """
    
    for rep in reps:
        body += f"<option value='{rep}'>{rep}</option>"
    
    body += """
                </select>
                <button onclick='bulkUpdate()' class='btn btn-success' style='padding:8px 16px; font-size:13px;'>Apply</button>
                <button onclick='bulkGenerateEmails()' class='btn' style='padding:8px 16px; font-size:13px; background:#667eea;'>📧 Generate Emails</button>
            </div>
        </div>
        
        <table>
            <tr>
                <th style='width:40px;'><input type='checkbox' id='select-all' onchange='toggleAll(this)'></th>
                <th>Business</th>
                <th>Industry</th>
                <th>Rep</th>
                <th>Status</th>
                <th>Source</th>
                <th>Activities</th>
                <th>Last Activity</th>
                <th style='width:200px;'>Quick Actions</th>
            </tr>
    """

    for lead in leads:
        # Update activity count if needed
        if lead.activity_count != len(lead.logs):
            lead.update_activity_count(session)
            session.commit()
        
        tags = lead.get_tags()
        tags_display = ", ".join(tags[:3]) if tags else "-"
        if len(tags) > 3:
            tags_display += f" (+{len(tags)-3} more)"
        
        # Extract lead values to avoid attribute access in f-strings
        lead_id = lead.id
        lead_business_name = lead.business_name or 'N/A'
        lead_industry = lead.industry or '-'
        lead_rep = lead.assigned_rep or 'Unassigned'
        lead_status = lead.status
        lead_source = lead.source or '-'
        lead_activity_count = lead.activity_count
        lead_last_activity = lead.last_activity.strftime("%Y-%m-%d") if lead.last_activity else 'Never'
        lead_rep_url = lead.assigned_rep or ""
        lead_has_email = lead.email
        
        body += f"""
        <tr>
            <td><input type='checkbox' class='lead-checkbox' value='{lead_id}' onchange='updateSelectedCount()'></td>
            <td><b>{lead_business_name}</b></td>
            <td>{lead_industry}</td>
            <td>{lead_rep}</td>
            <td>
                <select onchange='quickStatusUpdate({lead_id}, this.value)' style='padding:4px 8px; border-radius:4px; border:1px solid #e2e8f0; font-size:12px;'>
    """
        
        for status in Lead.STATUS_OPTIONS:
            selected = 'selected' if status == lead_status else ''
            body += f"<option value='{status}' {selected}>{status}</option>"
        
        email_button = f'<a href="/lead/{lead_id}#email-section" class="btn" style="padding:4px 8px; font-size:11px; background:#667eea;" title="Email">📧</a>' if lead_has_email else ''
        
        body += f"""
                </select>
            </td>
            <td>{lead_source}</td>
            <td>{lead_activity_count}</td>
            <td>{lead_last_activity}</td>
            <td>
                <div style='display:flex; gap:3px; flex-wrap:wrap;'>
                    <a href='/dialer?rep={lead_rep_url}&lead_id={lead_id}' class='btn' style='padding:4px 8px; font-size:11px; background:#28a745;' title='Call'>📞</a>
                    <a href='/lead/{lead_id}' class='btn' style='padding:4px 8px; font-size:11px;' title='View'>👁️</a>
                    {email_button}
                    <button onclick='quickLogActivity({lead_id}, "Call", "Attempted")' class='btn' style='padding:4px 8px; font-size:11px; background:#ffa502; color:white; border:none; cursor:pointer;' title='Quick Log Call'>✓</button>
                </div>
            </td>
        </tr>
        """

    body += """</table>
    
    <div style='margin-top:20px; display:flex; justify-content:center; align-items:center; gap:10px;'>
    """
    
    # Pagination controls
    if total_pages > 1:
        body += "<div style='display:flex; gap:5px; align-items:center;'>"
        if page > 1:
            prev_url = f"/?page={page-1}&rep={filter_rep}&status={filter_status}&industry={filter_industry}&timeframe={filter_timeframe}"
            body += f"<a href='{prev_url}' class='btn' style='padding:8px 16px;'>&lt; Previous</a>"
        
        # Page numbers
        start_page = max(1, page - 2)
        end_page = min(total_pages, page + 2)
        
        if start_page > 1:
            first_url = f"/?page=1&rep={filter_rep}&status={filter_status}&industry={filter_industry}&timeframe={filter_timeframe}"
            body += f"<a href='{first_url}' class='btn' style='padding:8px 12px;'>1</a>"
            if start_page > 2:
                body += "<span>...</span>"
        
        for p in range(start_page, end_page + 1):
            if p == page:
                body += f"<span class='btn' style='padding:8px 12px; background:#667eea; color:white;'>{p}</span>"
            else:
                page_url = f"/?page={p}&rep={filter_rep}&status={filter_status}&industry={filter_industry}&timeframe={filter_timeframe}"
                body += f"<a href='{page_url}' class='btn' style='padding:8px 12px;'>{p}</a>"
        
        if end_page < total_pages:
            if end_page < total_pages - 1:
                body += "<span>...</span>"
            last_url = f"/?page={total_pages}&rep={filter_rep}&status={filter_status}&industry={filter_industry}&timeframe={filter_timeframe}"
            body += f"<a href='{last_url}' class='btn' style='padding:8px 12px;'>{total_pages}</a>"
        
        if page < total_pages:
            next_url = f"/?page={page+1}&rep={filter_rep}&status={filter_status}&industry={filter_industry}&timeframe={filter_timeframe}"
            body += f"<a href='{next_url}' class='btn' style='padding:8px 16px;'>Next &gt;</a>"
        
        body += "</div>"
    
    body += """
    </div>
    
    <script>
        function toggleAll(checkbox) {
            const checkboxes = document.querySelectorAll('.lead-checkbox');
            checkboxes.forEach(cb => cb.checked = checkbox.checked);
            updateSelectedCount();
        }
        
        function selectAll() {
            document.querySelectorAll('.lead-checkbox').forEach(cb => cb.checked = true);
            const selectAll = document.getElementById('select-all');
            if (selectAll) selectAll.checked = true;
            updateSelectedCount();
        }
        
        function selectNone() {
            document.querySelectorAll('.lead-checkbox').forEach(cb => cb.checked = false);
            const selectAll = document.getElementById('select-all');
            if (selectAll) selectAll.checked = false;
            updateSelectedCount();
        }
        
        function updateSelectedCount() {
            const count = document.querySelectorAll('.lead-checkbox:checked').length;
            const countEl = document.getElementById('selected-count');
            if (countEl) countEl.textContent = count + ' selected';
        }
        
        function quickStatusUpdate(leadId, newStatus) {
            fetch('/lead/' + leadId + '/quick-status', {
                method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: 'status=' + encodeURIComponent(newStatus)
            }).then(() => {
                const row = event.target.closest('tr');
                if (row) {
                    row.style.background = '#e8f5e9';
                    setTimeout(() => row.style.background = '', 1000);
                }
            });
        }
        
        function bulkUpdate() {
            const selected = Array.from(document.querySelectorAll('.lead-checkbox:checked')).map(cb => cb.value);
            if (selected.length === 0) {
                alert('Please select at least one lead');
                return;
            }
            
            const status = document.getElementById('bulk-status').value;
            const rep = document.getElementById('bulk-rep').value;
            
            if (!status && !rep) {
                alert('Please select a status or rep to update');
                return;
            }
            
            const form = document.createElement('form');
            form.method = 'POST';
            form.action = '/bulk-update';
            
            selected.forEach(id => {
                const input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'lead_ids';
                input.value = id;
                form.appendChild(input);
            });
            
            if (status) {
                const input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'status';
                input.value = status;
                form.appendChild(input);
            }
            
            if (rep) {
                const input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'assigned_rep';
                input.value = rep;
                form.appendChild(input);
            }
            
            document.body.appendChild(form);
            form.submit();
        }
        
        function bulkGenerateEmails() {
            const selected = Array.from(document.querySelectorAll('.lead-checkbox:checked')).map(cb => cb.value);
            if (selected.length === 0) {
                alert('Please select at least one lead');
                return;
            }
            
            if (!confirm(`Generate emails for ${selected.length} selected leads?`)) {
                return;
            }
            
            const form = document.createElement('form');
            form.method = 'POST';
            form.action = '/bulk-generate-emails';
            
            selected.forEach(id => {
                const input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'lead_ids';
                input.value = id;
                form.appendChild(input);
            });
            
            document.body.appendChild(form);
            form.submit();
        }
        
        function quickLogActivity(leadId, activityType, outcome) {
            if (!confirm(`Quick log: ${activityType} - ${outcome}?`)) {
                return;
            }
            
            fetch('/lead/' + leadId + '/quick-log', {
                method: 'POST',
                headers: {'Content-Type': 'application/x-www-form-urlencoded'},
                body: `activity_type=${activityType}&outcome=${outcome}`
            })
            .then(response => response.json())
            .then(data => {
                if (data.success) {
                    const row = event.target.closest('tr');
                    if (row) {
                        row.style.background = '#e8f5e9';
                        setTimeout(() => location.reload(), 500);
                    }
                } else {
                    alert('Error: ' + (data.error || 'Unknown error'));
                }
            })
            .catch(error => alert('Error: ' + error));
        }
    </script>
    </div>"""

    return render_template_string(BASE_HTML, title="Katana Outreach Dashboard", body=body)


# ---------------------------------------------------------
# CONFIGURATION (Update Settings)
# ---------------------------------------------------------

@app.route("/config", methods=["GET", "POST"])
def config():
    global TOTAL_TARGET, TEAM_SIZE, TOUCHPOINTS_PER_BUSINESS, pacing_calc
    
    if request.method == "POST":
        try:
            total_target = int(request.form.get("total_target", TOTAL_TARGET))
            team_size = int(request.form.get("team_size", TEAM_SIZE))
            touchpoints = int(request.form.get("touchpoints_per_business", TOUCHPOINTS_PER_BUSINESS))
            
            # Validate inputs
            if total_target < 1:
                raise ValueError("Total target must be at least 1")
            if team_size < 1:
                raise ValueError("Team size must be at least 1")
            if touchpoints < 1:
                raise ValueError("Touchpoints per business must be at least 1")
            
            TOTAL_TARGET = total_target
            TEAM_SIZE = team_size
            TOUCHPOINTS_PER_BUSINESS = touchpoints
            
            # Update pacing calculator - triggers automatic recalculation
            pacing_calc.update_total_target(TOTAL_TARGET)
            pacing_calc.update_team_size(TEAM_SIZE)
            pacing_calc.update_touchpoints(TOUCHPOINTS_PER_BUSINESS)
            
            return redirect(url_for("dashboard"))
        except (ValueError, TypeError) as e:
            error_msg = str(e) if isinstance(e, ValueError) else "Invalid input. Please enter valid numbers."
            body = f"""
            <div class='card'>
                <h3>Configuration Error</h3>
                <p style='color:#e53e3e;'>{error_msg}</p>
                <a href='/config' class='btn'>Go Back</a>
            </div>
            """
            return render_template_string(BASE_HTML, title="Configuration Error", body=body)
    
    # Extract pacing_calc values to local variables for f-string interpolation
    pacing_days_per_year = pacing_calc.days_per_year
    pacing_weeks_per_year = pacing_calc.weeks_per_year
    pacing_months_per_year = pacing_calc.months_per_year
    
    body = f"""
    <div class='card'>
        <h3>Configuration Settings</h3>
        <p>Update these values to automatically recalculate all targets and pacing.</p>
        <form method='POST'>
            <div class='stat-row'>
                <span class='stat-label'>Total Outreach Goal (businesses/year):</span>
                <input type='number' name='total_target' value='{TOTAL_TARGET}' style='width:150px; padding:5px;'>
            </div>
            <div class='stat-row'>
                <span class='stat-label'>Team Size:</span>
                <input type='number' name='team_size' value='{TEAM_SIZE}' style='width:150px; padding:5px;'>
            </div>
            <div class='stat-row'>
                <span class='stat-label'>Touchpoints per Business:</span>
                <input type='number' name='touchpoints_per_business' value='{TOUCHPOINTS_PER_BUSINESS}' style='width:150px; padding:5px;'>
            </div>
            <br>
            <button class='btn' type='submit'>Update & Recalculate</button>
            <a class='btn' href='/' style='margin-left:10px;'>Cancel</a>
        </form>
    </div>
    
    <div class='card'>
        <h3>Current Configuration</h3>
        <p><b>Total Target:</b> {TOTAL_TARGET} businesses/year</p>
        <p><b>Team Size:</b> {TEAM_SIZE} people</p>
        <p><b>Touchpoints per Business:</b> {TOUCHPOINTS_PER_BUSINESS} (Call, Email, Follow-up)</p>
        <p><b>Timeframe:</b> {pacing_days_per_year} days/year, {pacing_weeks_per_year} weeks/year, {pacing_months_per_year} months/year</p>
    </div>
    """
    return render_template_string(BASE_HTML, title="Configuration", body=body)


# ---------------------------------------------------------
# CREATE LEAD
# ---------------------------------------------------------

@app.route("/new", methods=["GET", "POST"])
def new_lead():
    if request.method == "POST":
        # Validate required fields
        business_name = sanitize_input(request.form.get("business_name", ""), max_length=200)
        if not business_name:
            return render_template_string(BASE_HTML, title="Error", 
                body="<div class='card'><h3>Error</h3><p>Business name is required.</p><a href='/new' class='btn'>Go Back</a></div>")
        
        # Get and sanitize form data
        email = sanitize_input(request.form.get("email", ""), max_length=255)
        if email and not validate_email(email):
            return render_template_string(BASE_HTML, title="Error", 
                body="<div class='card'><h3>Error</h3><p>Invalid email address format.</p><a href='/new' class='btn'>Go Back</a></div>")
        
        # Get tags from form (comma-separated)
        tags_input = request.form.get("tags", "")
        tags_list = [sanitize_input(tag.strip(), max_length=50) for tag in tags_input.split(",") if tag.strip()] if tags_input else []
        
        # Auto-assignment logic
        assigned_rep = sanitize_input(request.form.get("assigned_rep", ""), max_length=100)
        auto_assign = request.form.get("auto_assign", "") == "on"
        assignment_method = request.form.get("assignment_method", "even")
        
        if auto_assign and not assigned_rep:
            industry = sanitize_input(request.form.get("industry", ""), max_length=100)
            if assignment_method == "specialty":
                # You can configure rep specialties here or in a config file
                rep_specialties = {}  # Add your rep specialties mapping here
                assigned_rep = auto_assign_lead_by_specialty(session, industry, rep_specialties)
            else:
                assigned_rep = auto_assign_lead_evenly(session, industry)
        
        lead = Lead(
            business_name=business_name,
            industry=sanitize_input(request.form.get("industry", ""), max_length=100) or None,
            contact_name=sanitize_input(request.form.get("contact_name", ""), max_length=200) or None,
            email=email or None,
            phone=sanitize_input(request.form.get("phone", ""), max_length=50) or None,
            source=sanitize_input(request.form.get("source", ""), max_length=100) or None,
            assigned_rep=assigned_rep or None,
            status=request.form.get("status", "Not Contacted") if request.form.get("status", "Not Contacted") in Lead.STATUS_OPTIONS else "Not Contacted",
            notes=sanitize_input(request.form.get("notes", ""), max_length=2000) or None,
        )
        lead.set_tags(tags_list)
        lead.activity_count = 0
        
        session.add(lead)
        if not safe_commit(session, "Failed to create lead. Please try again."):
            return render_template_string(BASE_HTML, title="Error", 
                body="<div class='card'><h3>Error</h3><p>An error occurred while saving the lead. Please try again.</p><a href='/new' class='btn'>Go Back</a></div>")
        return redirect(url_for("dashboard"))
    
    # Get available reps for dropdown
    reps = get_available_reps(session)
    
    body = f"""
    <div class='card'>
        <h3>Create New Lead</h3>
        <form method='POST'>
            <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px;'>
                <div>
                    <p><b>Business Name *</b><br>
                    <input name='business_name' required style='width:100%; padding:8px;'></p>
                    
                    <p><b>Industry</b><br>
                    <input name='industry' style='width:100%; padding:8px;' placeholder='e.g., Technology, Healthcare'></p>
                    
                    <p><b>Contact Name</b><br>
                    <input name='contact_name' style='width:100%; padding:8px;'></p>
                    
                    <p><b>Contact Email</b><br>
                    <input type='email' name='email' style='width:100%; padding:8px;'></p>
                    
                    <p><b>Contact Phone</b><br>
                    <input type='tel' name='phone' style='width:100%; padding:8px;'></p>
                </div>
                
                <div>
                    <p><b>Source</b><br>
                    <select name='source' style='width:100%; padding:8px;'>
                        <option value=''>Select Source</option>
    """
    
    for source in Lead.SOURCE_OPTIONS:
        body += f"<option value='{source}'>{source}</option>"
    
    body += f"""
                    </select></p>
                    
                    <p><b>Status</b><br>
                    <select name='status' style='width:100%; padding:8px;'>
    """
    
    for status in Lead.STATUS_OPTIONS:
        selected = 'selected' if status == 'Not Contacted' else ''
        body += f"<option value='{status}' {selected}>{status}</option>"
    
    body += f"""
                    </select></p>
                    
                    <p><b>Assigned Rep</b><br>
                    <select name='assigned_rep' style='width:100%; padding:8px;'>
                        <option value=''>Select Rep</option>
    """
    
    for rep in reps:
        body += f"<option value='{rep}'>{rep}</option>"
    
    body += """
                    </select></p>
                    
                    <p>
                        <input type='checkbox' name='auto_assign' id='auto_assign' onchange='toggleAssignmentMethod()'>
                        <label for='auto_assign'><b>Auto-assign lead</b></label>
                    </p>
                    
                    <p id='assignment_method' style='display:none;'>
                        <b>Assignment Method:</b><br>
                        <input type='radio' name='assignment_method' value='even' checked> Even Distribution<br>
                        <input type='radio' name='assignment_method' value='specialty'> By Specialty
                    </p>
                    
                    <p><b>Tags</b> (comma-separated)<br>
                    <input name='tags' style='width:100%; padding:8px;' placeholder='e.g., inbound, enterprise, hot-lead'></p>
                </div>
            </div>
            
            <p><b>Notes</b><br>
            <textarea name='notes' rows='4' style='width:100%; padding:8px;'></textarea></p>
            
            <button class='btn' type='submit'>Save Lead</button>
            <a class='btn' href='/' style='margin-left:10px; background:#666;'>Cancel</a>
        </form>
    </div>
    
    <script>
        function toggleAssignmentMethod() {{
            var checkbox = document.getElementById('auto_assign');
            var methodDiv = document.getElementById('assignment_method');
            methodDiv.style.display = checkbox.checked ? 'block' : 'none';
        }}
    </script>
    """
    return render_template_string(BASE_HTML, title="New Lead", body=body)


# ---------------------------------------------------------
# LEAD DETAIL PAGE
# ---------------------------------------------------------

@app.route("/lead/<int:lead_id>/quick-status", methods=["POST"])
def quick_status_update(lead_id):
    """Quick status update endpoint."""
    from flask import jsonify
    lead = session.query(Lead).get(lead_id)
    if lead:
        new_status = request.form.get('status')
        if new_status in Lead.STATUS_OPTIONS:
            lead.status = new_status
            if not safe_commit(session):
                return jsonify({"success": False, "error": "Failed to update"}), 500
            return jsonify({"success": True}), 200
    return jsonify({"success": False, "error": "Lead not found"}), 400


@app.route("/lead/<int:lead_id>/quick-log", methods=["POST"])
def quick_log_activity(lead_id):
    """Quick log activity endpoint for one-click logging."""
    from flask import jsonify
    lead = session.query(Lead).get(lead_id)
    if not lead:
        return jsonify({"success": False, "error": "Lead not found"}), 404
    
    activity_type = request.form.get('activity_type', '')
    outcome = request.form.get('outcome', '')
    
    if not activity_type:
        return jsonify({"success": False, "error": "Activity type required"}), 400
    
    # Create log entry
    log = Log(
        lead_id=lead_id,
        activity_type=activity_type,
        outcome=outcome,
        notes=f"Quick logged: {activity_type} - {outcome}",
        timestamp=datetime.utcnow()
    )
    
    # Set activity-specific fields
    if activity_type == "Call":
        log.call_outcome = outcome
    
    session.add(log)
    lead.last_activity = datetime.utcnow()
    
    # Update status based on outcome
    if outcome in Lead.STATUS_OPTIONS:
        lead.status = outcome
    
    if not safe_commit(session):
        return jsonify({"success": False, "error": "Failed to log activity"}), 500
    
    # Update activity count
    lead.update_activity_count(session)
    session.commit()
    
    return jsonify({"success": True}), 200


@app.route("/lead/<int:lead_id>/generate-email")
def generate_email_for_lead_page(lead_id):
    """Generate email preview for lead detail page."""
    from flask import jsonify
    
    lead = session.query(Lead).get(lead_id)
    if not lead:
        return jsonify({"success": False, "error": "Lead not found"}), 404
    
    if not lead.email:
        return jsonify({"success": False, "error": "Lead has no email address"}), 400
    
    template_id = request.args.get('template_id')
    if not template_id:
        return jsonify({"success": False, "error": "Template ID required"}), 400
    
    try:
        template_id = int(template_id)
    except (ValueError, TypeError):
        return jsonify({"success": False, "error": "Invalid template ID"}), 400
    
    template = session.query(EmailTemplate).get(template_id)
    if not template:
        return jsonify({"success": False, "error": "Template not found"}), 404
    
    # Render template with lead data
    subject, body = render_email_template(template, lead, lead.assigned_rep)
    
    if not subject or not body:
        return jsonify({"success": False, "error": "Failed to render template"}), 500
    
    return jsonify({
        "success": True,
        "to": lead.email,
        "subject": subject,
        "body": body
    })


@app.route("/bulk-update", methods=["POST"])
def bulk_update():
    """Bulk update leads (status and/or rep assignment)."""
    lead_ids = request.form.getlist('lead_ids')
    new_status = request.form.get('status')
    new_rep = request.form.get('assigned_rep')
    
    updated = 0
    for lead_id in lead_ids:
        try:
            lead = session.query(Lead).get(int(lead_id))
            if lead:
                if new_status and new_status in Lead.STATUS_OPTIONS:
                    lead.status = new_status
                if new_rep:
                    lead.assigned_rep = new_rep
                updated += 1
        except (ValueError, TypeError, AttributeError):
            continue
    
    if not safe_commit(session, "Failed to update leads. Please try again."):
        flash("An error occurred while updating leads.", "error")
    return redirect(request.referrer or '/')


@app.route("/bulk-generate-emails", methods=["POST"])
def bulk_generate_emails():
    """Bulk generate emails for selected leads."""
    lead_ids = request.form.getlist('lead_ids')
    
    if not lead_ids:
        flash("No leads selected.", "error")
        return redirect(request.referrer or '/')
    
    generated_count = 0
    skipped_count = 0
    
    for lead_id in lead_ids:
        try:
            lead = session.query(Lead).get(int(lead_id))
            if not lead or not lead.email:
                skipped_count += 1
                continue
            
            # Check if already has pending email
            existing = session.query(GeneratedEmail).filter_by(
                lead_id=lead.id,
                status="pending_review"
            ).first()
            
            if existing:
                skipped_count += 1
                continue
            
            # Determine category based on status
            category = None
            if lead.status == "Not Contacted":
                category = "intro"
            elif lead.status in ["Attempted", "Follow-up Needed"]:
                category = "follow_up"
            elif lead.status == "Connected":
                category = "value_prop"
            
            if category:
                gen_email = generate_email_for_lead(session, lead.id, category=category, rep_name=lead.assigned_rep)
                if gen_email:
                    generated_count += 1
        except (ValueError, TypeError, AttributeError):
            skipped_count += 1
            continue
    
    flash(f"Generated {generated_count} emails. {skipped_count} skipped (no email or already pending).", "success")
    return redirect('/emails/pending')


@app.route("/search")
def search_leads():
    """Quick search for leads."""
    query = request.args.get('q', '').strip()
    if not query:
        return redirect('/')
    
    leads = session.query(Lead).filter(
        (Lead.business_name.ilike(f'%{query}%')) |
        (Lead.contact_name.ilike(f'%{query}%')) |
        (Lead.email.ilike(f'%{query}%')) |
        (Lead.phone.ilike(f'%{query}%')) |
        (Lead.industry.ilike(f'%{query}%'))
    ).limit(100).all()
    
    body = f"""
    <div class='card'>
        <h3>Search Results for "{query}"</h3>
        <p>Found {len(leads)} leads</p>
        <table>
            <tr>
                <th>Business</th>
                <th>Contact</th>
                <th>Phone</th>
                <th>Email</th>
                <th>Status</th>
                <th>Rep</th>
                <th>Action</th>
            </tr>
    """
    
    for lead in leads:
        body += f"""
        <tr>
            <td><b>{lead.business_name or 'N/A'}</b></td>
            <td>{lead.contact_name or '-'}</td>
            <td>{lead.phone or '-'}</td>
            <td>{lead.email or '-'}</td>
            <td>{lead.status}</td>
            <td>{lead.assigned_rep or 'Unassigned'}</td>
            <td><a href='/lead/{lead.id}' class='btn' style='padding:4px 8px; font-size:11px;'>View</a></td>
        </tr>
        """
    
    body += "</table></div>"
    
    return render_template_string(BASE_HTML, title=f"Search: {query}", body=body)


@app.route("/bulk-import", methods=["GET", "POST"])
def bulk_import():
    """Bulk import leads from CSV."""
    if request.method == "GET":
        body = """
        <div class='card'>
            <h3>Bulk Import Leads</h3>
            <p>Upload a CSV file with the following columns:</p>
            <ul>
                <li><b>business_name</b> (required)</li>
                <li><b>contact_name</b></li>
                <li><b>email</b></li>
                <li><b>phone</b></li>
                <li><b>industry</b></li>
                <li><b>source</b></li>
                <li><b>status</b></li>
                <li><b>assigned_rep</b></li>
            </ul>
            <form method='POST' enctype='multipart/form-data'>
                <p><b>CSV File:</b><br>
                <input type='file' name='csv_file' accept='.csv' required style='padding:10px; width:100%; max-width:400px;'></p>
                <p><b>Auto-assign to rep:</b><br>
                <select name='auto_assign' style='width:100%; max-width:400px; padding:10px;'>
                    <option value=''>No auto-assignment</option>
                    <option value='evenly'>Assign evenly</option>
                </select></p>
                <button type='submit' class='btn btn-success' style='padding:12px 24px;'>Import Leads</button>
            </form>
        </div>
        """
        return render_template_string(BASE_HTML, title="Bulk Import", body=body)
    
    # Handle POST
    import csv
    import io
    
    if 'csv_file' not in request.files:
        return redirect('/bulk-import')
    
    file = request.files['csv_file']
    if file.filename == '':
        return redirect('/bulk-import')
    
    auto_assign = request.form.get('auto_assign', '')
    stream = io.StringIO(file.stream.read().decode("UTF8"), newline=None)
    csv_reader = csv.DictReader(stream)
    
    imported = 0
    errors = []
    
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    for i, row in enumerate(csv_reader, 1):
        try:
            if not row.get('business_name'):
                errors.append(f"Row {i}: Missing business_name")
                continue
            
            lead = Lead(
                business_name=row.get('business_name', '').strip(),
                contact_name=row.get('contact_name', '').strip() or None,
                email=row.get('email', '').strip() or None,
                phone=row.get('phone', '').strip() or None,
                industry=row.get('industry', '').strip() or None,
                source=row.get('source', '').strip() or None,
                status=row.get('status', 'Not Contacted').strip() or 'Not Contacted',
                assigned_rep=row.get('assigned_rep', '').strip() or None
            )
            
            if auto_assign == 'evenly' and not lead.assigned_rep and reps:
                lead.assigned_rep = auto_assign_lead_evenly(session, reps)
            
            session.add(lead)
            imported += 1
        except Exception as e:
            errors.append(f"Row {i}: {str(e)}")
    
    if not safe_commit(session, "Failed to import leads. Some leads may not have been saved."):
        errors.append("Database error occurred during import. Some leads may not have been saved.")
    
    body = f"""
    <div class='card'>
        <h3>Import Complete</h3>
        <p><b>Imported:</b> {imported} leads</p>
    """
    
    if errors:
        body += f"<p><b>Errors:</b> {len(errors)}</p><ul>"
        for error in errors[:10]:
            body += f"<li>{error}</li>"
        if len(errors) > 10:
            body += f"<li>... and {len(errors) - 10} more errors</li>"
        body += "</ul>"
    
    body += """
        <a href='/' class='btn'>Back to Dashboard</a>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Import Complete", body=body)


@app.route("/lead/<int:lead_id>", methods=["GET", "POST"])
def lead_detail(lead_id):
    lead = session.query(Lead).get(lead_id)
    
    if not lead:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        # Handle email sending
        if "send_email" in request.form:
            template_id = request.form.get("template_id")
            email_subject = request.form.get("email_subject", "")
            email_body = request.form.get("email_body", "")
            
            if not email_subject or not email_body:
                flash("Subject and body are required.", "error")
                return redirect(url_for("lead_detail", lead_id=lead_id))
            
            # Create log entry for sent email
            log = Log(
                lead_id=lead_id,
                activity_type="Email",
                outcome="Sent",
                notes=f"Sent email: {email_subject}",
                email_subject=email_subject,
                automation_triggered=False
            )
            session.add(log)
            
            # Update lead
            lead.last_activity = datetime.utcnow()
            if lead.status == "Not Contacted":
                lead.status = "Attempted"
            
            if not safe_commit(session, "Failed to send email. Please try again."):
                flash("An error occurred while sending the email.", "error")
                return redirect(url_for("lead_detail", lead_id=lead_id))
            
            # Update activity count
            lead.update_activity_count(session)
            session.commit()
            
            flash(f"Email sent successfully to {lead.email}!", "success")
            return redirect(url_for("lead_detail", lead_id=lead_id))
        
        # Handle activity logging
        if "log_activity" in request.form:
            activity_type = request.form.get("activity_type", "")
            
            log = Log(
                lead_id=lead_id,
                activity_type=activity_type,
                outcome=request.form.get("outcome", ""),
                notes=request.form.get("notes", "")
            )
            
            # Call-specific fields
            if activity_type == "Call":
                log.call_outcome = request.form.get("call_outcome", "")
                call_duration = request.form.get("call_duration", "")
                if call_duration:
                    try:
                        log.call_duration = int(call_duration)
                    except (ValueError, TypeError):
                        pass
                log.call_notes = request.form.get("call_notes", "")
            
            # Email-specific fields
            elif activity_type == "Email":
                log.email_subject = request.form.get("email_subject", "")
                log.email_opened = request.form.get("email_opened") == "on"
                log.email_clicked = request.form.get("email_clicked") == "on"
                log.email_read_receipt = request.form.get("email_read_receipt") == "on"
                log.email_bounced = request.form.get("email_bounced") == "on"
                opened_count = request.form.get("email_opened_count", "")
                if opened_count:
                    try:
                        log.email_opened_count = int(opened_count)
                    except (ValueError, TypeError):
                        pass
                clicked_count = request.form.get("email_clicked_count", "")
                if clicked_count:
                    try:
                        log.email_clicked_count = int(clicked_count)
                    except (ValueError, TypeError):
                        pass
            
            # Meeting-specific fields
            elif activity_type == "Meeting":
                log.meeting_scheduled = request.form.get("meeting_scheduled") == "on"
                meeting_date_str = request.form.get("meeting_date", "")
                if meeting_date_str:
                    try:
                        log.meeting_date = datetime.strptime(meeting_date_str, "%Y-%m-%dT%H:%M")
                    except (ValueError, TypeError):
                        pass
                meeting_duration = request.form.get("meeting_duration", "")
                if meeting_duration:
                    try:
                        log.meeting_duration = int(meeting_duration)
                    except (ValueError, TypeError):
                        pass
                log.meeting_link = request.form.get("meeting_link", "")
            
            # Follow-up fields
            follow_up_needed = request.form.get("follow_up_needed") == "on"
            log.follow_up_needed = follow_up_needed
            if follow_up_needed:
                follow_up_days = request.form.get("follow_up_days", "3")
                try:
                    follow_up_days = int(follow_up_days)
                except (ValueError, TypeError):
                    follow_up_days = 3
                log.follow_up_date = datetime.utcnow() + timedelta(days=follow_up_days)
            
            # Attachments
            attachments_input = request.form.get("attachments", "")
            if attachments_input:
                attachments_list = [a.strip() for a in attachments_input.split(",") if a.strip()]
                log.set_attachments(attachments_list)
            
            lead.last_activity = datetime.utcnow()
            session.add(log)
            if not safe_commit(session, "Failed to log activity. Please try again."):
                return render_template_string(BASE_HTML, title="Error", 
                    body="<div class='card'><h3>Error</h3><p>An error occurred while saving the activity. Please try again.</p><a href='/lead/" + str(lead_id) + "' class='btn'>Go Back</a></div>")
            
            # Create follow-up reminder if needed
            if follow_up_needed:
                follow_up_days = request.form.get("follow_up_days", "3")
                try:
                    follow_up_days = int(follow_up_days)
                except (ValueError, TypeError):
                    follow_up_days = 3
                create_follow_up_reminder(
                    session, lead_id, log.id, follow_up_days,
                    reminder_type="follow_up",
                    message=request.form.get("follow_up_message", "")
                )
            
            # Update activity count after commit
            lead.update_activity_count(session)
            # Update status if outcome was provided
            if request.form.get("outcome"):
                lead.status = request.form.get("outcome")
            
            # Pause sequences if rep logged contact manually
            check_and_pause_sequences(session, lead_id)
            
            session.commit()
            return redirect(url_for("lead_detail", lead_id=lead_id))
        
        # Handle lead update
        elif "update_lead" in request.form:
            lead.business_name = request.form.get("business_name", lead.business_name)
            lead.industry = request.form.get("industry", lead.industry)
            lead.contact_name = request.form.get("contact_name", lead.contact_name)
            lead.email = request.form.get("email", lead.email)
            lead.phone = request.form.get("phone", lead.phone)
            lead.source = request.form.get("source", lead.source)
            lead.assigned_rep = request.form.get("assigned_rep", lead.assigned_rep)
            lead.status = request.form.get("status", lead.status)
            lead.notes = request.form.get("notes", lead.notes)
            
            # Update tags
            tags_input = request.form.get("tags", "")
            tags_list = [tag.strip() for tag in tags_input.split(",") if tag.strip()] if tags_input else []
            lead.set_tags(tags_list)
            
            if not safe_commit(session, "Failed to update lead. Please try again."):
                return render_template_string(BASE_HTML, title="Error", 
                    body="<div class='card'><h3>Error</h3><p>An error occurred while updating the lead. Please try again.</p><a href='/lead/" + str(lead_id) + "' class='btn'>Go Back</a></div>")
            return redirect(url_for("lead_detail", lead_id=lead_id))

    # Update activity count if needed
    if lead.activity_count != len(lead.logs):
        lead.update_activity_count(session)
        session.commit()
    
    logs = session.query(Log).filter_by(lead_id=lead_id).order_by(Log.timestamp.desc()).all()
    tags = lead.get_tags()
    reps = get_available_reps(session)
    
    # Get active sequences for this lead
    active_sequences = session.query(SequenceExecution).filter_by(
        lead_id=lead_id,
        stopped=False
    ).all()

    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
    </div>
    
    <div class='card'>
        <h3>📋 {lead.business_name or 'Unnamed Lead'}</h3>
        
        <div style='display:grid; grid-template-columns:1fr 1fr; gap:20px; margin-top:20px;'>
            <div>
                <h4>Business Information</h4>
                <p><b>Business Name:</b> {lead.business_name or 'N/A'}</p>
                <p><b>Industry:</b> {lead.industry or 'Not specified'}</p>
                <p><b>Source:</b> {lead.source or 'Not specified'}</p>
                <p><b>Tags:</b> {', '.join(tags) if tags else 'None'}</p>
            </div>
            
            <div>
                <h4>Contact Information</h4>
                <p><b>Contact Name:</b> {lead.contact_name or 'N/A'}</p>
                <p><b>Email:</b> {lead.email or 'N/A'}</p>
                <p><b>Phone:</b> {lead.phone or 'N/A'}</p>
            </div>
        </div>
        
        <div style='margin-top:20px; padding-top:20px; border-top:2px solid #eee;'>
            <h4>Assignment & Status</h4>
            <p><b>Assigned Rep:</b> {lead.assigned_rep or 'Unassigned'}</p>
            <p><b>Status:</b> <span style='padding:4px 8px; background:#e0e0e0; border-radius:4px;'>{lead.status}</span></p>
            <p><b>Activity Count:</b> {lead.activity_count}</p>
            <p><b>Last Activity:</b> {lead.last_activity.strftime("%Y-%m-%d %H:%M") if lead.last_activity else 'Never'}</p>
        </div>
        
        <div style='margin-top:20px; padding-top:20px; border-top:2px solid #eee;'>
            <h4>Notes</h4>
            <p>{lead.notes or 'No notes'}</p>
        </div>
        
        <div style='margin-top:20px;'>
            <a class='btn' href='#edit' onclick='toggleEdit()'>✏️ Edit Lead</a>
            <a class='btn' href='/sequences/assign/{lead.id}' style='margin-left:10px; background:#9c27b0;'>📧 Assign Sequence</a>
            <a class='btn' href='/dialer?rep={lead.assigned_rep or ""}&lead_id={lead.id}' style='margin-left:10px; background:#28a745;'>📞 Call</a>
        </div>
    </div>
    
    <div class='card' id='email-section'>
        <h3>📧 Send Email - Quick Outreach</h3>
        <p>Select a template to auto-generate a personalized email for this lead. All lead information will be automatically filled in.</p>
    """
    
    # Get available templates, grouped by category
    all_templates = session.query(EmailTemplate).order_by(EmailTemplate.category, EmailTemplate.name).all()
    templates_by_category = {}
    for template in all_templates:
        category = template.category or "General"
        if category not in templates_by_category:
            templates_by_category[category] = []
        templates_by_category[category].append(template)
    
    # Determine suggested template based on lead status
    suggested_category = None
    if lead.status == "Not Contacted":
        suggested_category = "intro"
    elif lead.status in ["Attempted", "Follow-up Needed"]:
        suggested_category = "follow_up"
    elif lead.status == "Connected":
        suggested_category = "value_prop"
    
    body += """
        <div style='margin-top:15px;'>
            <div style='display:grid; grid-template-columns:repeat(auto-fit, minmax(250px, 1fr)); gap:10px;'>
    """
    
    for category, templates in templates_by_category.items():
        for template in templates:
            is_suggested = (suggested_category == category and template.is_default) or (suggested_category == category and len(templates) == 1)
            suggested_badge = " ⭐ Suggested" if is_suggested else ""
            body += f"""
                <div style='border:2px solid {'#667eea' if is_suggested else '#e2e8f0'}; border-radius:8px; padding:15px; background:{'#f0f4ff' if is_suggested else '#fff'};'>
                    <h4 style='margin:0 0 10px 0;'>{template.name}{suggested_badge}</h4>
                    <p style='font-size:0.9em; color:#666; margin:5px 0;'><b>Subject:</b> {template.subject[:60]}{'...' if len(template.subject) > 60 else ''}</p>
                    <p style='font-size:0.85em; color:#999; margin:5px 0;'>Category: {category.replace('_', ' ').title()}</p>
                    <button onclick='generateEmail({lead_id}, {template.id})' class='btn' style='width:100%; margin-top:10px; padding:8px;'>Generate & Preview</button>
                </div>
            """
    
    body += """
            </div>
        </div>
        
        <div id='email_preview' style='display:none; margin-top:20px; padding:20px; background:#f5f5f5; border-radius:8px;'>
            <h4>Email Preview</h4>
            <form method='POST' id='send_email_form'>
                <input type='hidden' name='send_email' value='1'>
                <input type='hidden' name='template_id' id='preview_template_id'>
                <p><b>To:</b> <span id='preview_to'></span></p>
                <p><b>Subject:</b><br>
                <input type='text' name='email_subject' id='preview_subject' required style='width:100%; padding:8px; margin-top:5px;'></p>
                <p><b>Body:</b><br>
                <textarea name='email_body' id='preview_body' rows='12' required style='width:100%; padding:8px; margin-top:5px; font-family:inherit;'></textarea></p>
                <div style='margin-top:15px;'>
                    <button type='submit' class='btn btn-success'>✓ Send Email</button>
                    <button type='button' class='btn btn-secondary' onclick='closePreview()' style='margin-left:10px;'>Cancel</button>
                    <button type='button' class='btn' onclick='editEmail()' style='margin-left:10px;'>✏️ Edit</button>
                </div>
            </form>
        </div>
    </div>
    
    <script>
        function generateEmail(leadId, templateId) {
            fetch('/lead/' + leadId + '/generate-email?template_id=' + templateId)
                .then(response => response.json())
                .then(data => {
                    if (data.success) {
                        document.getElementById('preview_to').textContent = data.to;
                        document.getElementById('preview_subject').value = data.subject;
                        document.getElementById('preview_body').value = data.body;
                        document.getElementById('preview_template_id').value = templateId;
                        document.getElementById('email_preview').style.display = 'block';
                        document.getElementById('email_preview').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                    } else {
                        alert('Error generating email: ' + (data.error || 'Unknown error'));
                    }
                })
                .catch(error => {
                    alert('Error: ' + error);
                });
        }
        
        function closePreview() {
            document.getElementById('email_preview').style.display = 'none';
        }
        
        function editEmail() {
            // Fields are already editable, this function can be used for future enhancements
            document.getElementById('preview_subject').focus();
        }
    </script>
    
    <div class='card'>
        <h3>📧 Active Sequences</h3>
    """
    
    if active_sequences:
        body += "<table><tr><th>Sequence</th><th>Started</th><th>Current Step</th><th>Status</th><th>Actions</th></tr>"
        for exec in active_sequences:
            sequence = exec.sequence
            status = "⏸️ Paused" if exec.paused else "🛑 Stopped" if exec.stopped else "▶️ Active" if not exec.completed_at else "✅ Completed"
            body += f"""
            <tr>
                <td><b>{sequence.name}</b></td>
                <td>{exec.started_at.strftime('%Y-%m-%d')}</td>
                <td>{exec.current_step} / {len(sequence.steps)}</td>
                <td>{status}</td>
                <td>
                    <a class='btn' href='/sequences/exec/{exec.id}' style='padding:4px 8px; font-size:0.9em;'>View</a>
                </td>
            </tr>
            """
        body += "</table>"
    else:
        body += f"<p>No active sequences. <a href='/sequences/assign/{lead.id}'>Assign a sequence</a> to automate outreach.</p>"
    
    body += """
    </div>
    
    <div class='card' id='edit_form' style='display:none;'>
        <h3>Edit Lead</h3>
        <form method='POST'>
            <input type='hidden' name='update_lead' value='1'>
            <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px;'>
                <div>
                    <p><b>Business Name *</b><br>
                    <input name='business_name' value='""" + (lead.business_name or "") + """' required style='width:100%; padding:8px;'></p>
                    
                    <p><b>Industry</b><br>
                    <input name='industry' value='""" + (lead.industry or "") + """' style='width:100%; padding:8px;'></p>
                    
                    <p><b>Contact Name</b><br>
                    <input name='contact_name' value='""" + (lead.contact_name or "") + """' style='width:100%; padding:8px;'></p>
                    
                    <p><b>Email</b><br>
                    <input type='email' name='email' value='""" + (lead.email or "") + """' style='width:100%; padding:8px;'></p>
                    
                    <p><b>Phone</b><br>
                    <input type='tel' name='phone' value='""" + (lead.phone or "") + """' style='width:100%; padding:8px;'></p>
                </div>
                
                <div>
                    <p><b>Source</b><br>
                    <select name='source' style='width:100%; padding:8px;'>
                        <option value=''>Select Source</option>
    """
    
    for source in Lead.SOURCE_OPTIONS:
        selected = 'selected' if lead.source == source else ''
        body += f"<option value='{source}' {selected}>{source}</option>"
    
    body += f"""
                    </select></p>
                    
                    <p><b>Status</b><br>
                    <select name='status' style='width:100%; padding:8px;'>
    """
    
    for status in Lead.STATUS_OPTIONS:
        selected = 'selected' if lead.status == status else ''
        body += f"<option value='{status}' {selected}>{status}</option>"
    
    body += f"""
                    </select></p>
                    
                    <p><b>Assigned Rep</b><br>
                    <select name='assigned_rep' style='width:100%; padding:8px;'>
                        <option value=''>Unassigned</option>
    """
    
    for rep in reps:
        selected = 'selected' if lead.assigned_rep == rep else ''
        body += f"<option value='{rep}' {selected}>{rep}</option>"
    
    body += """
                    </select></p>
                    
                    <p><b>Tags</b> (comma-separated)<br>
                    <input name='tags' value='""" + ", ".join(tags) + """' style='width:100%; padding:8px;'></p>
                </div>
            </div>
            
            <p><b>Notes</b><br>
            <textarea name='notes' rows='4' style='width:100%; padding:8px;'>""" + (lead.notes or "") + """</textarea></p>
            
            <button class='btn' type='submit'>Save Changes</button>
            <a class='btn' href='#' onclick='toggleEdit(); return false;' style='margin-left:10px; background:#666;'>Cancel</a>
        </form>
    </div>
    
    <div class='card'>
        <h3>➕ Log New Activity</h3>
        <form method='POST' id='activity_form'>
            <input type='hidden' name='log_activity' value='1'>
            
            <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px; margin-bottom:15px;'>
                <div>
                    <p><b>Activity Type *</b><br>
                    <select name='activity_type' id='activity_type' required style='width:100%; padding:8px;' onchange='showActivityFields()'>
                        <option value=''>Select Type</option>
                        <option value='Call'>Call</option>
                        <option value='Email'>Email</option>
                        <option value='Follow-up'>Follow-up</option>
                        <option value='Meeting'>Meeting</option>
                        <option value='LinkedIn'>LinkedIn</option>
                        <option value='Other'>Other</option>
                    </select></p>
                </div>
                
                <div>
                    <p><b>Update Status</b><br>
                    <select name='outcome' style='width:100%; padding:8px;'>
                        <option value=''>Keep Current Status</option>
    """
    
    for status in Lead.STATUS_OPTIONS:
        body += f"<option value='{status}'>{status}</option>"
    
    body += """
                    </select></p>
                </div>
            </div>
            
            <!-- Call-specific fields -->
            <div id='call_fields' style='display:none; background:#f5f5f5; padding:15px; border-radius:8px; margin-bottom:15px;'>
                <h4>Call Details</h4>
                <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px;'>
                    <div>
                        <p><b>Call Outcome</b><br>
                        <select name='call_outcome' style='width:100%; padding:8px;'>
                            <option value=''>Select Outcome</option>
                            <option value='Connected'>Connected</option>
                            <option value='Voicemail'>Voicemail</option>
                            <option value='No Answer'>No Answer</option>
                            <option value='Busy'>Busy</option>
                            <option value='Wrong Number'>Wrong Number</option>
                            <option value='Not Interested'>Not Interested</option>
                        </select></p>
                    </div>
                    <div>
                        <p><b>Duration (seconds)</b><br>
                        <input type='number' name='call_duration' style='width:100%; padding:8px;' placeholder='e.g., 300'></p>
                    </div>
                </div>
                <p><b>Call Notes</b><br>
                <textarea name='call_notes' rows='3' style='width:100%; padding:8px;' placeholder='Detailed notes from the call...'></textarea></p>
            </div>
            
            <!-- Email-specific fields -->
            <div id='email_fields' style='display:none; background:#f5f5f5; padding:15px; border-radius:8px; margin-bottom:15px;'>
                <h4>Email Details</h4>
                <p><b>Email Subject</b><br>
                <input type='text' name='email_subject' style='width:100%; padding:8px;' placeholder='Email subject line'></p>
                
                <div style='display:grid; grid-template-columns:repeat(2, 1fr); gap:15px; margin-top:10px;'>
                    <div>
                        <p><b>Email Tracking</b><br>
                        <label><input type='checkbox' name='email_opened'> Opened</label><br>
                        <label><input type='checkbox' name='email_clicked'> Clicked</label><br>
                        <label><input type='checkbox' name='email_read_receipt'> Read Receipt</label><br>
                        <label><input type='checkbox' name='email_bounced'> Bounced</label></p>
                    </div>
                    <div>
                        <p><b>Engagement Counts</b><br>
                        <input type='number' name='email_opened_count' style='width:100%; padding:8px; margin-bottom:5px;' placeholder='Times opened' min='0'><br>
                        <input type='number' name='email_clicked_count' style='width:100%; padding:8px;' placeholder='Times clicked' min='0'></p>
                    </div>
                </div>
            </div>
            
            <!-- Meeting-specific fields -->
            <div id='meeting_fields' style='display:none; background:#f5f5f5; padding:15px; border-radius:8px; margin-bottom:15px;'>
                <h4>Meeting Details</h4>
                <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px;'>
                    <div>
                        <p><b>Meeting Scheduled</b><br>
                        <label><input type='checkbox' name='meeting_scheduled'> Yes, meeting is scheduled</label></p>
                        <p><b>Meeting Date & Time</b><br>
                        <input type='datetime-local' name='meeting_date' style='width:100%; padding:8px;'></p>
                    </div>
                    <div>
                        <p><b>Duration (minutes)</b><br>
                        <input type='number' name='meeting_duration' style='width:100%; padding:8px;' placeholder='e.g., 30'></p>
                        <p><b>Meeting Link</b><br>
                        <input type='url' name='meeting_link' style='width:100%; padding:8px;' placeholder='Zoom, Teams, etc.'></p>
                    </div>
                </div>
            </div>
            
            <!-- Follow-up reminder fields -->
            <div style='background:#fff3cd; padding:15px; border-radius:8px; margin-bottom:15px; border-left:4px solid #ffc107;'>
                <h4>Follow-up Reminder</h4>
                <label><input type='checkbox' name='follow_up_needed' id='follow_up_needed' onchange='toggleFollowUpFields()'> Schedule follow-up reminder</label>
                <div id='follow_up_fields' style='display:none; margin-top:10px;'>
                    <div style='display:grid; grid-template-columns:1fr 2fr; gap:15px;'>
                        <div>
                            <p><b>Follow-up in (days)</b><br>
                            <input type='number' name='follow_up_days' value='3' min='1' style='width:100%; padding:8px;'></p>
                        </div>
                        <div>
                            <p><b>Reminder Message</b><br>
                            <input type='text' name='follow_up_message' style='width:100%; padding:8px;' placeholder='Optional reminder note'></p>
                        </div>
                    </div>
                </div>
            </div>
            
            <!-- Attachments -->
            <div style='margin-bottom:15px;'>
                <p><b>Attachments</b> (comma-separated file names/paths)<br>
                <input type='text' name='attachments' style='width:100%; padding:8px;' placeholder='e.g., quote.pdf, deck.pptx'></p>
                <small style='color:#666;'>Note: Store actual files in your file system and reference them here</small>
            </div>
            
            <p><b>Notes</b><br>
            <textarea name='notes' rows='4' style='width:100%; padding:8px;' placeholder='Add activity notes...'></textarea></p>
            
            <button class='btn' type='submit'>Log Activity</button>
        </form>
    </div>
    
    <script>
        function showActivityFields() {
            var activityType = document.getElementById('activity_type').value;
            document.getElementById('call_fields').style.display = activityType === 'Call' ? 'block' : 'none';
            document.getElementById('email_fields').style.display = activityType === 'Email' ? 'block' : 'none';
            document.getElementById('meeting_fields').style.display = activityType === 'Meeting' ? 'block' : 'none';
        }
        
        function toggleFollowUpFields() {
            var checkbox = document.getElementById('follow_up_needed');
            var fields = document.getElementById('follow_up_fields');
            fields.style.display = checkbox.checked ? 'block' : 'none';
        }
    </script>
    
    <div class='card'>
        <h3>📝 Activity History ({len(logs)} activities)</h3>
        <table>
            <tr>
                <th>Date & Time</th>
                <th>Type</th>
                <th>Details</th>
                <th>Outcome</th>
                <th>Notes</th>
            </tr>
    """

    for log in logs:
        details = []
        
        # Call details
        if log.activity_type == "Call":
            if log.call_outcome:
                details.append(f"Outcome: {log.call_outcome}")
            if log.call_duration:
                minutes = log.call_duration // 60
                seconds = log.call_duration % 60
                details.append(f"Duration: {minutes}m {seconds}s")
        
        # Email details
        elif log.activity_type == "Email":
            if log.email_subject:
                details.append(f"Subject: {log.email_subject}")
            email_tracking = []
            if log.email_opened:
                email_tracking.append(f"Opened ({log.email_opened_count or 0}x)")
            if log.email_clicked:
                email_tracking.append(f"Clicked ({log.email_clicked_count or 0}x)")
            if log.email_read_receipt:
                email_tracking.append("Read Receipt")
            if log.email_bounced:
                email_tracking.append("Bounced")
            if email_tracking:
                details.append(", ".join(email_tracking))
        
        # Meeting details
        elif log.activity_type == "Meeting":
            if log.meeting_scheduled:
                details.append("Scheduled")
            if log.meeting_date:
                details.append(f"Date: {log.meeting_date.strftime('%Y-%m-%d %H:%M')}")
            if log.meeting_duration:
                details.append(f"Duration: {log.meeting_duration}min")
        
        # Attachments
        attachments = log.get_attachments()
        if attachments:
            details.append(f"Attachments: {len(attachments)}")
        
        # Automation
        if log.automation_triggered:
            details.append(f"🤖 {log.automation_type}")
        
        details_str = " | ".join(details) if details else "-"
        
        body += f"""
        <tr>
            <td>{log.timestamp.strftime("%Y-%m-%d %H:%M")}</td>
            <td><b>{log.activity_type or 'N/A'}</b></td>
            <td style='font-size:0.9em; color:#666;'>{details_str}</td>
            <td>{log.outcome or '-'}</td>
            <td>{log.notes or '-'}</td>
        </tr>
        """
    
    if not logs:
        body += "<tr><td colspan='5' style='text-align:center; padding:20px;'>No activities logged yet.</td></tr>"

    body += """
        </table>
    </div>
    
    <div class='card'>
        <h3>⏰ Follow-up Reminders</h3>
    """
    
    # Get follow-up reminders for this lead
    reminders = session.query(FollowUpReminder).filter_by(
        lead_id=lead_id,
        completed=False
    ).order_by(FollowUpReminder.reminder_date).all()
    
    if reminders:
        body += "<table><tr><th>Reminder Date</th><th>Type</th><th>Message</th><th>Status</th></tr>"
        for reminder in reminders:
            due_soon = reminder.reminder_date <= datetime.utcnow()
            status_class = "alert-behind" if due_soon else "alert-on-pace"
            body += f"""
            <tr>
                <td>{reminder.reminder_date.strftime("%Y-%m-%d %H:%M")}</td>
                <td>{reminder.reminder_type}</td>
                <td>{reminder.message or '-'}</td>
                <td><span class='{status_class}' style='padding:4px 8px; border-radius:4px;'>{'Due Now' if due_soon else 'Upcoming'}</span></td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No active follow-up reminders.</p>"
    
    body += """
    </div>
    
    <script>
        function toggleEdit() {
            var form = document.getElementById('edit_form');
            form.style.display = form.style.display === 'none' ? 'block' : 'none';
        }
    </script>
    """

    return render_template_string(BASE_HTML, title=f"Lead: {lead.business_name}", body=body)


# ---------------------------------------------------------
# ACTIVITY LOGS BY REP (Management View)
# ---------------------------------------------------------

@app.route("/activities")
def activities():
    """View all activities, filterable by rep and timeframe."""
    filter_rep = request.args.get('rep', '')
    filter_timeframe = request.args.get('timeframe', 'all')
    
    # Start with all logs
    logs_query = session.query(Log).join(Lead).order_by(Log.timestamp.desc())
    
    # Apply filters
    if filter_rep:
        logs_query = logs_query.filter(Lead.assigned_rep == filter_rep)
    
    if filter_timeframe != 'all':
        now = datetime.utcnow()
        if filter_timeframe == 'today':
            start = datetime.combine(date.today(), datetime.min.time())
            logs_query = logs_query.filter(Log.timestamp >= start)
        elif filter_timeframe == 'week':
            days_since_monday = now.weekday()
            start = datetime.combine((date.today() - timedelta(days=days_since_monday)), datetime.min.time())
            logs_query = logs_query.filter(Log.timestamp >= start)
        elif filter_timeframe == 'month':
            start = datetime(now.year, now.month, 1)
            logs_query = logs_query.filter(Log.timestamp >= start)
    
    logs = logs_query.limit(500).all()  # Limit to prevent performance issues
    
    # Get reps for filter
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
    </div>
    
    <div class='card'>
        <h3>Activity Logs (Management View)</h3>
        
        <div style='background:#f5f5f5; padding:15px; border-radius:8px; margin-bottom:15px;'>
            <form method='GET' style='display:grid; grid-template-columns:1fr 1fr auto; gap:10px; align-items:end;'>
                <div>
                    <label><b>Filter by Rep:</b></label><br>
                    <select name='rep' style='width:100%; padding:5px;'>
                        <option value=''>All Reps</option>
    """
    
    for rep in reps:
        selected = 'selected' if filter_rep == rep else ''
        body += f"<option value='{rep}' {selected}>{rep}</option>"
    
    body += f"""
                    </select>
                </div>
                <div>
                    <label><b>Timeframe:</b></label><br>
                    <select name='timeframe' style='width:100%; padding:5px;'>
                        <option value='all' {'selected' if filter_timeframe == 'all' else ''}>All Time</option>
                        <option value='today' {'selected' if filter_timeframe == 'today' else ''}>Today</option>
                        <option value='week' {'selected' if filter_timeframe == 'week' else ''}>This Week</option>
                        <option value='month' {'selected' if filter_timeframe == 'month' else ''}>This Month</option>
                    </select>
                </div>
                <div>
                    <button class='btn' type='submit'>Apply Filters</button>
                    <a class='btn' href='/activities' style='margin-left:10px; background:#666;'>Clear</a>
                </div>
            </form>
        </div>
        
        <p><b>Showing {len(logs)} activities</b></p>
        
        <table>
            <tr>
                <th>Date & Time</th>
                <th>Business</th>
                <th>Rep</th>
                <th>Activity Type</th>
                <th>Outcome</th>
                <th>Notes</th>
            </tr>
    """
    
    for log in logs:
        lead = log.lead
        body += f"""
        <tr>
            <td>{log.timestamp.strftime("%Y-%m-%d %H:%M")}</td>
            <td><a href='/lead/{lead.id}'>{lead.business_name or 'N/A'}</a></td>
            <td>{lead.assigned_rep or 'Unassigned'}</td>
            <td>{log.activity_type or 'N/A'}</td>
            <td>{log.outcome or '-'}</td>
            <td>{log.notes or '-'}</td>
        </tr>
        """
    
    if not logs:
        body += "<tr><td colspan='6' style='text-align:center; padding:20px;'>No activities found.</td></tr>"
    
    body += """
        </table>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Activity Logs", body=body)


# ---------------------------------------------------------
# FOLLOW-UP REMINDERS
# ---------------------------------------------------------

@app.route("/reminders")
def reminders():
    """View all follow-up reminders across all leads."""
    filter_rep = request.args.get('rep', '')
    filter_status = request.args.get('status', 'all')  # all, due, upcoming
    
    # Start with all reminders
    reminders_query = session.query(FollowUpReminder).join(Lead).filter(
        FollowUpReminder.completed == False
    )
    
    # Apply filters
    if filter_rep:
        reminders_query = reminders_query.filter(Lead.assigned_rep == filter_rep)
    
    now = datetime.utcnow()
    if filter_status == 'due':
        reminders_query = reminders_query.filter(FollowUpReminder.reminder_date <= now)
    elif filter_status == 'upcoming':
        reminders_query = reminders_query.filter(FollowUpReminder.reminder_date > now)
    
    reminders = reminders_query.order_by(FollowUpReminder.reminder_date).all()
    
    # Get reps for filter
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
    </div>
    
    <div class='card'>
        <h3>⏰ Follow-up Reminders</h3>
        
        <div style='background:#f5f5f5; padding:15px; border-radius:8px; margin-bottom:15px;'>
            <form method='GET' style='display:grid; grid-template-columns:1fr 1fr auto; gap:10px; align-items:end;'>
                <div>
                    <label><b>Filter by Rep:</b></label><br>
                    <select name='rep' style='width:100%; padding:5px;'>
                        <option value=''>All Reps</option>
    """
    
    for rep in reps:
        selected = 'selected' if filter_rep == rep else ''
        body += f"<option value='{rep}' {selected}>{rep}</option>"
    
    body += f"""
                    </select>
                </div>
                <div>
                    <label><b>Status:</b></label><br>
                    <select name='status' style='width:100%; padding:5px;'>
                        <option value='all' {'selected' if filter_status == 'all' else ''}>All</option>
                        <option value='due' {'selected' if filter_status == 'due' else ''}>Due Now</option>
                        <option value='upcoming' {'selected' if filter_status == 'upcoming' else ''}>Upcoming</option>
                    </select>
                </div>
                <div>
                    <button class='btn' type='submit'>Apply Filters</button>
                    <a class='btn' href='/reminders' style='margin-left:10px; background:#666;'>Clear</a>
                </div>
            </form>
        </div>
        
        <p><b>Showing {len(reminders)} reminders</b></p>
        
        <table>
            <tr>
                <th>Due Date</th>
                <th>Lead</th>
                <th>Rep</th>
                <th>Type</th>
                <th>Message</th>
                <th>Status</th>
            </tr>
    """
    
    for reminder in reminders:
        lead = reminder.lead
        due_soon = reminder.reminder_date <= now
        status_class = "alert-behind" if due_soon else "alert-on-pace"
        status_text = "Due Now" if due_soon else "Upcoming"
        
        body += f"""
        <tr>
            <td>{reminder.reminder_date.strftime("%Y-%m-%d %H:%M")}</td>
            <td><a href='/lead/{lead.id}'>{lead.business_name or 'N/A'}</a></td>
            <td>{lead.assigned_rep or 'Unassigned'}</td>
            <td>{reminder.reminder_type}</td>
            <td>{reminder.message or '-'}</td>
            <td><span class='{status_class}' style='padding:4px 8px; border-radius:4px;'>{status_text}</span></td>
        </tr>
        """
    
    if not reminders:
        body += "<tr><td colspan='6' style='text-align:center; padding:20px;'>No reminders found.</td></tr>"
    
    body += """
        </table>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Follow-up Reminders", body=body)


# ---------------------------------------------------------
# AUTOMATION & EMAIL TRACKING
# ---------------------------------------------------------

@app.route("/automation/check", methods=["GET", "POST"])
def check_automation():
    """Manually trigger automation check."""
    processed = check_and_process_automations(session)
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
    </div>
    
    <div class='card'>
        <h3>🤖 Automation Check Results</h3>
        <p><b>Processed {len(processed)} automation triggers:</b></p>
    """
    
    if processed:
        body += "<ul>"
        for item in processed:
            if item['type'] == 'follow_up_reminder':
                body += f"<li>Follow-up reminder created for <b>{item['lead_name']}</b> (Rep: {item['rep']})</li>"
            elif item['type'] == 'resend_sequence':
                body += f"<li>Resend sequence triggered for <b>{item['lead_name']}</b> (Rep: {item['rep']})</li>"
            elif item['type'] == 'engagement_alert':
                body += f"<li>High engagement alert for <b>{item['lead_name']}</b> - Email opened {item['open_count']} times!</li>"
        body += "</ul>"
    else:
        body += "<p>No automation triggers found at this time.</p>"
    
    body += """
        <br>
        <a class='btn' href='/'>Back to Dashboard</a>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Automation Check", body=body)


@app.route("/email/track/<int:log_id>", methods=["GET", "POST"])
def track_email(log_id):
    """
    Webhook endpoint for email tracking (opens, clicks, etc.)
    Usage: /email/track/123?event=open
    Events: open, click, read_receipt, bounce
    """
    event_type = request.args.get('event', 'open')
    count = request.args.get('count', '1')
    
    try:
        count = int(count)
    except (ValueError, TypeError):
        count = 1
    
    success = update_email_tracking(session, log_id, event_type, count)
    
    if success:
        # Return 1x1 pixel image for email tracking
        return app.response_class(
            response=b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xdb\x00\x00\x00\x00IEND\xaeB`\x82',
            mimetype='image/png'
        )
    else:
        return "Error", 404


# ---------------------------------------------------------
# DAILY WORKFLOW
# ---------------------------------------------------------

@app.route("/workflow")
def daily_workflow():
    """Daily workflow view for a rep."""
    rep_name = request.args.get('rep', '')
    
    # If no rep specified, get first available rep or show selection
    if not rep_name:
        all_leads = session.query(Lead).all()
        reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
        if reps:
            rep_name = reps[0]  # Default to first rep
        else:
            body = """
            <div style='margin-bottom:20px;'>
                <a class='btn' href='/'>&lt; Back to Dashboard</a>
            </div>
            <div class='card'>
                <h3>Daily Workflow</h3>
                <p>No reps found. Please assign leads to reps first.</p>
            </div>
            """
            return render_template_string(BASE_HTML, title="Daily Workflow", body=body)
    
    workflow = generate_daily_workflow(session, rep_name)
    
    # Get all reps for selector
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    # Format date
    today_formatted = date.today().strftime("%B %d, %Y")
    
    # Get pending emails for this rep
    rep_leads = session.query(Lead).filter_by(assigned_rep=rep_name).all()
    rep_lead_ids = [lead.id for lead in rep_leads] if rep_leads else []
    pending_emails_count = session.query(GeneratedEmail).filter(
        GeneratedEmail.lead_id.in_(rep_lead_ids),
        GeneratedEmail.status == "pending_review"
    ).count() if rep_lead_ids else 0
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
        <a class='btn' href='/dialer?rep={rep_name}' style='margin-left:10px; background:#28a745;'>📞 Sales Dialer</a>
        <a class='btn' href='/emails/pending?rep={rep_name}' style='margin-left:10px; background:#667eea;'>📧 Pending Emails ({pending_emails_count})</a>
        <a class='btn' href='/emails/generate' style='margin-left:10px; background:#ffc107; color:#000;'>🤖 Generate Emails</a>
    </div>
    
    <div class='card'>
        <h3>📋 Daily Workflow - {rep_name}</h3>
        <p><b>Date:</b> {today_formatted}</p>
        
        <div style='margin-bottom:15px;'>
            <label><b>Switch Rep:</b></label>
            <select onchange='window.location.href="/workflow?rep=" + this.value' style='padding:5px; margin-left:10px;'>
    """
    
    for rep in reps:
        selected = 'selected' if rep == rep_name else ''
        body += f"<option value='{rep}' {selected}>{rep}</option>"
    
    body += """
            </select>
        </div>
    </div>
    
    <div class='card'>
        <h3>🆕 New Leads Assigned Today ({len(workflow['new_leads'])})</h3>
    """
    
    if workflow['new_leads']:
        body += "<table><tr><th>Business</th><th>Contact</th><th>Phone</th><th>Status</th><th>Action</th></tr>"
        for lead in workflow['new_leads']:
            body += f"""
            <tr>
                <td><b>{lead.business_name or 'N/A'}</b></td>
                <td>{lead.contact_name or '-'}</td>
                <td>{lead.phone or '-'}</td>
                <td>{lead.status}</td>
                <td><a class='btn' href='/lead/{lead.id}' style='padding:4px 8px; font-size:0.9em;'>View</a></td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No new leads assigned today.</p>"
    
    body += f"""
    </div>
    
    <div class='card'>
        <h3>📞 Today's Call Targets ({len(workflow['call_targets'])})</h3>
    """
    
    if workflow['call_targets']:
        body += "<table><tr><th>Business</th><th>Contact</th><th>Phone</th><th>Last Activity</th><th>Action</th></tr>"
        for lead in workflow['call_targets'][:20]:  # Limit to 20
            body += f"""
            <tr>
                <td><b>{lead.business_name or 'N/A'}</b></td>
                <td>{lead.contact_name or '-'}</td>
                <td>{lead.phone or '-'}</td>
                <td>{lead.last_activity.strftime('%Y-%m-%d') if lead.last_activity else 'Never'}</td>
                <td><a class='btn' href='/dialer?rep={rep_name}&lead_id={lead.id}' style='padding:4px 8px; font-size:0.9em; background:#28a745;'>Call</a></td>
            </tr>
            """
        body += "</table>"
        if len(workflow['call_targets']) > 20:
            body += f"<p><i>Showing 20 of {len(workflow['call_targets'])} call targets</i></p>"
    else:
        body += "<p>No call targets for today.</p>"
    
    body += f"""
    </div>
    
    <div class='card'>
        <h3>📧 Today's Email Targets ({len(workflow['email_targets'])})</h3>
    """
    
    if workflow['email_targets']:
        body += "<table><tr><th>Business</th><th>Contact</th><th>Email</th><th>Last Activity</th><th>Action</th></tr>"
        for lead in workflow['email_targets'][:20]:
            body += f"""
            <tr>
                <td><b>{lead.business_name or 'N/A'}</b></td>
                <td>{lead.contact_name or '-'}</td>
                <td>{lead.email or '-'}</td>
                <td>{lead.last_activity.strftime('%Y-%m-%d') if lead.last_activity else 'Never'}</td>
                <td><a class='btn' href='/lead/{lead.id}' style='padding:4px 8px; font-size:0.9em;'>View</a></td>
            </tr>
            """
        body += "</table>"
        if len(workflow['email_targets']) > 20:
            body += f"<p><i>Showing 20 of {len(workflow['email_targets'])} email targets</i></p>"
    else:
        body += "<p>No email targets for today.</p>"
    
    body += f"""
    </div>
    
    <div class='card'>
        <h3>⏰ Follow-ups Due Today ({len(workflow['follow_ups_due'])})</h3>
    """
    
    if workflow['follow_ups_due']:
        body += "<table><tr><th>Business</th><th>Contact</th><th>Phone</th><th>Reason</th><th>Action</th></tr>"
        for lead in workflow['follow_ups_due']:
            reminders = [r for r in lead.follow_up_reminders if not r.completed and r.reminder_date.date() == date.today()]
            reason = reminders[0].message if reminders else "Follow-up needed"
            body += f"""
            <tr>
                <td><b>{lead.business_name or 'N/A'}</b></td>
                <td>{lead.contact_name or '-'}</td>
                <td>{lead.phone or '-'}</td>
                <td>{reason}</td>
                <td><a class='btn' href='/dialer?rep={rep_name}&lead_id={lead.id}' style='padding:4px 8px; font-size:0.9em; background:#28a745;'>Call</a></td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No follow-ups due today.</p>"
    
    body += f"""
    </div>
    
    <div class='card'>
        <h3>💼 Deals Pending Conversation ({len(workflow['deals_pending'])})</h3>
    """
    
    if workflow['deals_pending']:
        body += "<table><tr><th>Business</th><th>Contact</th><th>Phone</th><th>Last Activity</th><th>Action</th></tr>"
        for lead in workflow['deals_pending']:
            body += f"""
            <tr>
                <td><b>{lead.business_name or 'N/A'}</b></td>
                <td>{lead.contact_name or '-'}</td>
                <td>{lead.phone or '-'}</td>
                <td>{lead.last_activity.strftime('%Y-%m-%d') if lead.last_activity else 'Never'}</td>
                <td><a class='btn' href='/lead/{lead.id}' style='padding:4px 8px; font-size:0.9em;'>View</a></td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No deals pending conversation.</p>"
    
    body += f"""
    </div>
    
    <div class='card'>
        <h3>⚠️ Overdue Tasks ({len(workflow['overdue_tasks'])})</h3>
    """
    
    if workflow['overdue_tasks']:
        body += "<table><tr><th>Business</th><th>Contact</th><th>Phone</th><th>Days Overdue</th><th>Action</th></tr>"
        for lead in workflow['overdue_tasks']:
            reminders = [r for r in lead.follow_up_reminders if not r.completed and r.reminder_date < datetime.utcnow()]
            if reminders:
                days_overdue = (datetime.utcnow() - reminders[0].reminder_date).days
                body += f"""
                <tr>
                    <td><b>{lead.business_name or 'N/A'}</b></td>
                    <td>{lead.contact_name or '-'}</td>
                    <td>{lead.phone or '-'}</td>
                    <td><span style='color:red; font-weight:bold;'>{days_overdue} days</span></td>
                    <td><a class='btn' href='/dialer?rep={rep_name}&lead_id={lead.id}' style='padding:4px 8px; font-size:0.9em; background:#dc3545;'>Call Now</a></td>
                </tr>
                """
        body += "</table>"
    else:
        body += "<p>No overdue tasks. Great job!</p>"
    
    body += f"""
    </div>
    
    <div class='card'>
        <h3>📅 Meetings Scheduled Today ({len(workflow['meetings_scheduled'])})</h3>
    """
    
    if workflow['meetings_scheduled']:
        today_meetings = session.query(Log).filter(
            Log.lead_id.in_([l.id for l in workflow['meetings_scheduled']]),
            Log.activity_type == "Meeting",
            Log.meeting_scheduled == True,
            Log.meeting_date >= datetime.combine(date.today(), datetime.min.time()),
            Log.meeting_date <= datetime.combine(date.today(), datetime.max.time())
        ).order_by(Log.meeting_date).all()
        
        body += "<table><tr><th>Time</th><th>Business</th><th>Contact</th><th>Duration</th><th>Link</th></tr>"
        for meeting in today_meetings:
            lead = meeting.lead
            time_str = meeting.meeting_date.strftime('%H:%M') if meeting.meeting_date else 'N/A'
            duration_str = f"{meeting.meeting_duration}min" if meeting.meeting_duration else '-'
            link_str = f"<a href='{meeting.meeting_link}' target='_blank'>Join</a>" if meeting.meeting_link else '-'
            body += f"""
            <tr>
                <td><b>{time_str}</b></td>
                <td>{lead.business_name or 'N/A'}</td>
                <td>{lead.contact_name or '-'}</td>
                <td>{duration_str}</td>
                <td>{link_str}</td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No meetings scheduled for today.</p>"
    
    body += f"""
    </div>
    
    <div class='card'>
        <h3>📧 Email Automation</h3>
        <p>Auto-generate personalized emails for your leads. The system will create emails based on lead status and templates.</p>
        <div style='display:flex; gap:10px; margin-top:15px; flex-wrap:wrap;'>
            <a class='btn btn-success' href='/emails/generate'>🤖 Generate Emails for {rep_name}</a>
            <a class='btn' href='/emails/pending?rep={rep_name}'>Review Pending ({pending_emails_count})</a>
            <a class='btn' href='/templates'>Manage Templates</a>
        </div>
    </div>
    """
    
    return render_template_string(BASE_HTML, title=f"Daily Workflow - {rep_name}", body=body)


# ---------------------------------------------------------
# SALES DIALER VIEW
# ---------------------------------------------------------

@app.route("/dialer")
def sales_dialer():
    """Sales Dialer View - one click → call → log → next lead."""
    rep_name = request.args.get('rep', '')
    lead_id = request.args.get('lead_id', '')
    
    # If no rep specified, get first available
    if not rep_name:
        all_leads = session.query(Lead).all()
        reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
        if reps:
            rep_name = reps[0]
        else:
            body = """
            <div style='margin-bottom:20px;'>
                <a class='btn' href='/'>&lt; Back to Dashboard</a>
            </div>
            <div class='card'>
                <h3>Sales Dialer</h3>
                <p>No reps found. Please assign leads to reps first.</p>
            </div>
            """
            return render_template_string(BASE_HTML, title="Sales Dialer", body=body)
    
    # Get dialer queue
    queue = get_dialer_queue(session, rep_name)
    
    # If specific lead requested, find it in queue or add it
    current_lead = None
    current_index = 0
    
    if lead_id:
        try:
            lead_id = int(lead_id)
            for i, item in enumerate(queue):
                if item["lead"].id == lead_id:
                    current_lead = item["lead"]
                    current_index = i
                    break
            if not current_lead:
                # Lead not in queue, add it
                lead = session.query(Lead).get(lead_id)
                if lead and lead.assigned_rep == rep_name:
                    current_lead = lead
                    queue.insert(0, {"lead": lead, "priority": 0, "reason": "Selected"})
                    current_index = 0
        except (AttributeError, ValueError, TypeError):
            pass
    
    # If no current lead, get first from queue
    if not current_lead and queue:
        current_lead = queue[0]["lead"]
        current_index = 0
    
    # Get all reps for selector
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    if not current_lead:
        body = f"""
        <div style='margin-bottom:20px;'>
            <a class='btn' href='/'>&lt; Back to Dashboard</a>
            <a class='btn' href='/workflow?rep={rep_name}' style='margin-left:10px;'>📋 Daily Workflow</a>
        </div>
        <div class='card'>
            <h3>📞 Sales Dialer - {rep_name}</h3>
            <p>No leads in queue. All caught up!</p>
        </div>
        """
        return render_template_string(BASE_HTML, title="Sales Dialer", body=body)
    
    # Get next lead
    next_lead = queue[current_index + 1]["lead"] if current_index + 1 < len(queue) else None
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
        <a class='btn' href='/workflow?rep={rep_name}' style='margin-left:10px;'>📋 Daily Workflow</a>
        <select onchange='window.location.href="/dialer?rep=" + this.value' style='padding:5px; margin-left:10px;'>
    """
    
    for rep in reps:
        selected = 'selected' if rep == rep_name else ''
        body += f"<option value='{rep}' {selected}>{rep}</option>"
    
    body += f"""
        </select>
    </div>
    
    <div class='card' style='background:linear-gradient(135deg, #667eea 0%, #764ba2 100%); color:white;'>
        <h2 style='color:white; margin-top:0;'>📞 Sales Dialer</h2>
        <p><b>Rep:</b> {rep_name} | <b>Queue:</b> {len(queue)} leads | <b>Position:</b> {current_index + 1} of {len(queue)}</p>
    </div>
    
    <div class='card' style='border:3px solid #28a745;'>
        <div style='text-align:center; padding:20px;'>
            <h2 style='margin-top:0;'>{current_lead.business_name or 'Unnamed Lead'}</h2>
            <div style='font-size:1.2em; margin:20px 0;'>
                <p><b>Contact:</b> {current_lead.contact_name or 'N/A'}</p>
                <p><b>Phone:</b> <a href='tel:{current_lead.phone or ""}' style='color:#28a745; font-size:1.5em; font-weight:bold; text-decoration:none;'>{current_lead.phone or 'No phone'}</a></p>
                <p><b>Email:</b> {current_lead.email or 'N/A'}</p>
                <p><b>Status:</b> {current_lead.status}</p>
                <p><b>Reason:</b> {queue[current_index]['reason'] if current_index < len(queue) else 'Selected'}</p>
            </div>
            
            <div style='margin:30px 0;'>
                <a href='tel:{current_lead.phone or ""}' class='btn' style='background:#28a745; padding:15px 30px; font-size:1.2em; margin:10px;'>
                    📞 Call Now
                </a>
                <a href='/lead/{current_lead.id}' class='btn' style='background:#007bff; padding:15px 30px; font-size:1.2em; margin:10px;'>
                    👁️ View Details
                </a>
            </div>
        </div>
    </div>
    
    <div class='card'>
        <h3>⚡ Quick Log Call</h3>
        <form method='POST' action='/dialer/log' id='quick_log_form'>
            <input type='hidden' name='lead_id' value='{current_lead.id}'>
            <input type='hidden' name='rep' value='{rep_name}'>
            
            <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px;'>
                <div>
                    <p><b>Call Outcome *</b><br>
                    <select name='call_outcome' required style='width:100%; padding:10px; font-size:1.1em;'>
                        <option value=''>Select Outcome</option>
                        <option value='Connected'>✅ Connected</option>
                        <option value='Voicemail'>📱 Voicemail</option>
                        <option value='No Answer'>❌ No Answer</option>
                        <option value='Busy'>📞 Busy</option>
                        <option value='Wrong Number'>❓ Wrong Number</option>
                        <option value='Not Interested'>🚫 Not Interested</option>
                    </select></p>
                </div>
                <div>
                    <p><b>Duration (seconds)</b><br>
                    <input type='number' name='call_duration' style='width:100%; padding:10px; font-size:1.1em;' placeholder='e.g., 300'></p>
                </div>
            </div>
            
            <p><b>Quick Notes</b><br>
            <textarea name='notes' id='call_notes' rows='3' style='width:100%; padding:10px; font-size:1.1em;' placeholder='Add quick notes about the call...'></textarea></p>
            
            <div style='margin-top:15px;'>
                <button type='submit' class='btn' style='background:#28a745; padding:12px 25px; font-size:1.1em;'>
                    ✅ Log Call & Next Lead (Enter)
                </button>
                <div style='margin-top:10px; font-size:12px; color:#666;'>
                    <b>Keyboard Shortcuts:</b> 1=Connected, 2=Voicemail, 3=No Answer, 4=Busy, 5=Not Interested, Enter=Submit
                </div>
    """
    
    if next_lead:
        body += f"""
                <a href='/dialer?rep={rep_name}&lead_id={next_lead.id}' class='btn' style='background:#007bff; padding:12px 25px; font-size:1.1em; margin-left:10px;'>
                    ⏭️ Skip to Next
                </a>
        """
    
    body += """
            </div>
        </form>
    </div>
    
    <div class='card'>
        <h3>📋 Queue Preview (Next 5)</h3>
        <table>
            <tr><th>#</th><th>Business</th><th>Contact</th><th>Phone</th><th>Reason</th><th>Action</th></tr>
    """
    
    for i, item in enumerate(queue[current_index:current_index+6]):
        lead = item["lead"]
        is_current = i == 0
        row_style = "background:#e8f5e9;" if is_current else ""
        body += f"""
        <tr style='{row_style}'>
            <td>{current_index + i + 1}</td>
            <td><b>{lead.business_name or 'N/A'}</b> {'👈 Current' if is_current else ''}</td>
            <td>{lead.contact_name or '-'}</td>
            <td>{lead.phone or '-'}</td>
            <td>{item['reason']}</td>
            <td><a href='/dialer?rep={rep_name}&lead_id={lead.id}' class='btn' style='padding:4px 8px; font-size:0.9em;'>Select</a></td>
        </tr>
        """
    
    next_lead_url = f"/dialer?rep={rep_name}&lead_id={next_lead.id}" if next_lead else None
    
    body += f"""
        </table>
    </div>
    
    <script>
        // Keyboard shortcuts for dialer
        const outcomeSelect = document.querySelector('select[name="call_outcome"]');
        const notesField = document.getElementById('call_notes');
        const form = document.getElementById('quick_log_form');
        const nextLeadUrl = {'"' + next_lead_url + '"' if next_lead_url else 'null'};
        
        document.addEventListener('keydown', function(e) {{
            // Don't trigger shortcuts when typing in textarea
            if (e.target.tagName === 'TEXTAREA' || e.target.tagName === 'INPUT') {{
                if (e.key === 'Enter' && e.ctrlKey) {{
                    e.preventDefault();
                    form.submit();
                    return;
                }}
                return;
            }}
            
            // Number shortcuts for quick outcomes
            if (e.key >= '1' && e.key <= '5' && outcomeSelect) {{
                const outcomes = ['', 'Connected', 'Voicemail', 'No Answer', 'Busy', 'Not Interested'];
                const index = parseInt(e.key);
                if (outcomes[index]) {{
                    outcomeSelect.value = outcomes[index];
                    outcomeSelect.focus();
                }}
            }}
            
            // Enter to submit
            if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey) {{
                if (outcomeSelect && outcomeSelect.value) {{
                    e.preventDefault();
                    form.submit();
                }}
            }}
            
            // Arrow keys for navigation
            if (e.key === 'ArrowRight' && nextLeadUrl && nextLeadUrl !== 'null') {{
                window.location.href = nextLeadUrl;
            }}
        }});
        
        // Auto-focus on outcome select when page loads
        if (outcomeSelect) {{
            setTimeout(() => outcomeSelect.focus(), 100);
        }}
    </script>
    """
    
    return render_template_string(BASE_HTML, title="Sales Dialer", body=body)


@app.route("/dialer/log", methods=["POST"])
def dialer_log_call():
    """Quick log call from dialer view."""
    lead_id = request.form.get("lead_id")
    rep_name = request.form.get("rep")
    call_outcome = request.form.get("call_outcome")
    call_duration = request.form.get("call_duration", "")
    notes = request.form.get("notes", "")
    
    if not lead_id or not call_outcome:
        return redirect(url_for("sales_dialer", rep=rep_name))
    
    lead = session.query(Lead).get(lead_id)
    if not lead:
        return redirect(url_for("sales_dialer", rep=rep_name))
    
    # Create log
    log = Log(
        lead_id=int(lead_id),
        activity_type="Call",
        call_outcome=call_outcome,
        notes=notes,
        outcome=call_outcome  # Update status based on outcome
    )
    
    if call_duration:
        try:
            log.call_duration = int(call_duration)
        except (ValueError, TypeError):
            pass
    
    # Update lead
    lead.last_activity = datetime.utcnow()
    if call_outcome == "Connected":
        lead.status = "Connected"
    elif call_outcome == "Not Interested":
        lead.status = "Not Interested"
    elif call_outcome in ["Voicemail", "No Answer", "Busy"]:
        lead.status = "Attempted"
    
    session.add(log)
    session.commit()
    
    # Update activity count
    lead.update_activity_count(session)
    
    # Pause sequences if rep logged contact manually
    check_and_pause_sequences(session, int(lead_id))
    
    session.commit()
    
    # Get next lead in queue
    queue = get_dialer_queue(session, rep_name)
    next_lead = None
    for item in queue:
        if item["lead"].id != int(lead_id):
            next_lead = item["lead"]
            break
    
    if next_lead:
        return redirect(url_for("sales_dialer", rep=rep_name, lead_id=next_lead.id))
    else:
        return redirect(url_for("sales_dialer", rep=rep_name))


# ---------------------------------------------------------
# PERFORMANCE DASHBOARD
# ---------------------------------------------------------

@app.route("/performance")
def performance_dashboard():
    """Performance Dashboard for COO and Sales Leads."""
    period = request.args.get('period', 'week')  # day, week, month, all
    rep_filter = request.args.get('rep', '')  # Filter to specific rep or 'all'
    
    # Get all reps
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    # Get team metrics
    team_metrics = get_team_metrics(session)
    
    # Get leaderboard
    leaderboard = get_leaderboard(session, period)
    
    # Get rep-specific metrics if filtered
    rep_metrics = None
    rep_heatmap = None
    if rep_filter and rep_filter != 'all':
        rep_metrics = get_rep_metrics(session, rep_filter, period)
        rep_heatmap = get_activity_heatmap(session, rep_filter, days=30)
    
    # Pre-calculate period display name
    period_display = period.capitalize() if period else "Week"
    if period == 'all':
        period_display = "All Time"
    elif period == 'day':
        period_display = "Today"
    elif period == 'week':
        period_display = "This Week"
    elif period == 'month':
        period_display = "This Month"
    
    # Pre-calculate progress percentage
    progress_percentage = min(100, (team_metrics['total_activities'] / 6700 * 100)) if team_metrics['total_activities'] else 0
    progress_percentage_str = f"{progress_percentage:.1f}%"
    
    # Extract values for easier formatting
    total_activities = team_metrics['total_activities']
    total_leads_contacted = team_metrics['total_leads_contacted']
    daily_activities = team_metrics['daily_activities']
    weekly_activities = team_metrics['weekly_activities']
    pipeline = team_metrics['pipeline']
    
    # Extract pacing_calc values to local variables for f-string interpolation
    pacing_team_weekly = pacing_calc.team_weekly
    pacing_team_daily = pacing_calc.team_daily
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
    </div>
    
    <div class='card' style='background:linear-gradient(135deg, #667eea 0%, #764ba2 100%); color:white;'>
        <h2 style='color:white; margin-top:0;'>📊 Performance Dashboard</h2>
        <div style='display:flex; gap:20px; margin-top:15px;'>
            <div>
                <label><b>Period:</b></label>
                <select onchange='window.location.href="/performance?period=" + this.value + "&rep={rep_filter}"' style='padding:5px; margin-left:10px;'>
                    <option value='day' {'selected' if period == 'day' else ''}>Today</option>
                    <option value='week' {'selected' if period == 'week' else ''}>This Week</option>
                    <option value='month' {'selected' if period == 'month' else ''}>This Month</option>
                    <option value='all' {'selected' if period == 'all' else ''}>All Time</option>
                </select>
            </div>
            <div>
                <label><b>Rep:</b></label>
                <select onchange='window.location.href="/performance?period={period}&rep=" + this.value' style='padding:5px; margin-left:10px;'>
                    <option value='all' {'selected' if rep_filter == 'all' or not rep_filter else ''}>All Reps</option>
    """
    
    for rep in reps:
        selected = 'selected' if rep_filter == rep else ''
        body += f"<option value='{rep}' {selected}>{rep}</option>"
    
    body += f"""
                </select>
            </div>
        </div>
    </div>
    
    <!-- Team-Level Metrics -->
    <div class='card'>
        <h3>👥 Team-Level Metrics</h3>
        
        <div style='display:grid; grid-template-columns:repeat(3, 1fr); gap:20px; margin-bottom:20px;'>
            <div style='background:#f5f5f5; padding:15px; border-radius:8px; text-align:center;'>
                <h4 style='margin:0; color:#667eea;'>{total_activities:,}</h4>
                <p style='margin:5px 0;'><b>Total Activities</b></p>
            </div>
            <div style='background:#f5f5f5; padding:15px; border-radius:8px; text-align:center;'>
                <h4 style='margin:0; color:#28a745;'>{total_leads_contacted:,}</h4>
                <p style='margin:5px 0;'><b>Leads Contacted</b></p>
            </div>
            <div style='background:#f5f5f5; padding:15px; border-radius:8px; text-align:center;'>
                <h4 style='margin:0; color:#ffc107;'>{daily_activities:,}</h4>
                <p style='margin:5px 0;'><b>Today's Activities</b></p>
            </div>
        </div>
        
        <div style='background:#e8f5e9; padding:15px; border-radius:8px; margin-bottom:20px;'>
            <h4>Progress Toward 6,700 Goal</h4>
            <p><b>Total Activities:</b> {total_activities:,} / 6,700</p>
            <div style='background:#fff; height:30px; border-radius:15px; overflow:hidden; margin-top:10px;'>
                <div style='background:linear-gradient(90deg, #28a745 0%, #20c997 100%); height:100%; width:{progress_percentage}%; display:flex; align-items:center; justify-content:center; color:white; font-weight:bold;'>
                    {progress_percentage_str}
                </div>
            </div>
        </div>
        
        <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px;'>
            <div>
                <h4>📅 Daily/Weekly Pacing</h4>
                <p><b>Today:</b> {daily_activities} activities</p>
                <p><b>This Week:</b> {weekly_activities} activities</p>
                <p><b>Weekly Target:</b> {pacing_team_weekly:.1f} activities</p>
                <p><b>Daily Target:</b> {pacing_team_daily:.1f} activities</p>
            </div>
            <div>
                <h4>🎯 Pipeline Summary</h4>
                <table style='width:100%;'>
                    <tr><td>Not Contacted:</td><td><b>{pipeline['not_contacted']}</b></td></tr>
                    <tr><td>Attempted:</td><td><b>{pipeline['attempted']}</b></td></tr>
                    <tr><td>Connected:</td><td><b>{pipeline['connected']}</b></td></tr>
                    <tr><td>Follow-up Needed:</td><td><b>{pipeline['follow_up_needed']}</b></td></tr>
                    <tr><td style='color:#28a745;'><b>Qualified Leads:</b></td><td><b style='color:#28a745;'>{pipeline['qualified_leads']}</b></td></tr>
                    <tr><td style='color:#007bff;'><b>Meetings Set:</b></td><td><b style='color:#007bff;'>{pipeline['meetings_set']}</b></td></tr>
                    <tr><td style='color:#20c997;'><b>Converted:</b></td><td><b style='color:#20c997;'>{pipeline['converted']}</b></td></tr>
                    <tr><td>Not Interested:</td><td><b>{pipeline['not_interested']}</b></td></tr>
                </table>
            </div>
        </div>
    </div>
    
    <!-- Leaderboard -->
    <div class='card'>
        <h3>Performance Leaderboard ({period_display})</h3>
        <table>
            <tr>
                <th>Rank</th>
                <th>Rep</th>
                <th>Calls</th>
                <th>Emails</th>
                <th>Total Activities</th>
                <th>Qualified</th>
                <th>Converted</th>
                <th>Conversion Rate</th>
            </tr>
    """
    
    for i, entry in enumerate(leaderboard, 1):
        medal = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else f"{i}."
        body += f"""
        <tr>
            <td><b>{medal}</b></td>
            <td><b>{entry['rep']}</b></td>
            <td>{entry['calls']}</td>
            <td>{entry['emails']}</td>
            <td><b>{entry['activities']}</b></td>
            <td>{entry['qualified']}</td>
            <td>{entry['converted']}</td>
            <td>{entry['conversion_rate']:.1f}%</td>
        </tr>
        """
    
    body += """
        </table>
    </div>
    
    <!-- Industry Breakdown -->
    <div class='card'>
        <h3>🏭 Industry Breakdown</h3>
        <table>
            <tr>
                <th>Industry</th>
                <th>Total Leads</th>
                <th>Qualified</th>
                <th>Converted</th>
                <th>Qualification Rate</th>
                <th>Conversion Rate</th>
            </tr>
    """
    
    for industry, data in sorted(team_metrics['industries'].items(), key=lambda x: x[1]['total'], reverse=True):
        qual_rate = (data['qualified'] / data['total'] * 100) if data['total'] > 0 else 0
        conv_rate = (data['converted'] / data['total'] * 100) if data['total'] > 0 else 0
        body += f"""
        <tr>
            <td><b>{industry}</b></td>
            <td>{data['total']}</td>
            <td>{data['qualified']}</td>
            <td>{data['converted']}</td>
            <td>{qual_rate:.1f}%</td>
            <td>{conv_rate:.1f}%</td>
        </tr>
        """
    
    if not team_metrics['industries']:
        body += "<tr><td colspan='6' style='text-align:center; padding:20px;'>No industry data available.</td></tr>"
    
    body += """
        </table>
    </div>
    """
    
    # Rep-Level Metrics (if rep selected)
    if rep_filter and rep_filter != 'all' and rep_metrics:
        body += f"""
    <div class='card'>
        <h3>👤 Rep-Level Metrics: {rep_filter}</h3>
        
        <div style='display:grid; grid-template-columns:repeat(4, 1fr); gap:15px; margin-bottom:20px;'>
            <div style='background:#e3f2fd; padding:15px; border-radius:8px; text-align:center;'>
                <h4 style='margin:0; color:#1976d2;'>{rep_metrics['calls_made']}</h4>
                <p style='margin:5px 0;'><b>Calls Made</b></p>
            </div>
            <div style='background:#f3e5f5; padding:15px; border-radius:8px; text-align:center;'>
                <h4 style='margin:0; color:#7b1fa2;'>{rep_metrics['emails_sent']}</h4>
                <p style='margin:5px 0;'><b>Emails Sent</b></p>
            </div>
            <div style='background:#e8f5e9; padding:15px; border-radius:8px; text-align:center;'>
                <h4 style='margin:0; color:#388e3c;'>{rep_metrics['follow_ups_completed']}</h4>
                <p style='margin:5px 0;'><b>Follow-ups Completed</b></p>
            </div>
            <div style='background:#fff3e0; padding:15px; border-radius:8px; text-align:center;'>
                <h4 style='margin:0; color:#f57c00;'>{rep_metrics['new_leads_touched']}</h4>
                <p style='margin:5px 0;'><b>New Leads Touched</b></p>
            </div>
        </div>
        
        <div style='display:grid; grid-template-columns:1fr 1fr; gap:20px; margin-bottom:20px;'>
            <div style='background:#f5f5f5; padding:15px; border-radius:8px;'>
                <h4>📊 Conversion Metrics</h4>
                <p><b>Total Leads:</b> {rep_metrics['total_leads']}</p>
                <p><b>Qualified Leads:</b> {rep_metrics['qualified_leads']}</p>
                <p><b>Converted:</b> {rep_metrics['converted']}</p>
                <p><b>Conversion Rate:</b> <span style='font-size:1.5em; color:#28a745; font-weight:bold;'>{rep_metrics['conversion_rate']:.1f}%</span></p>
            </div>
            <div style='background:#f5f5f5; padding:15px; border-radius:8px;'>
                <h4>📈 Activity Summary</h4>
                <p><b>Total Activities:</b> {rep_metrics['total_activities']}</p>
                <p><b>Meetings Set:</b> {rep_metrics['meetings_set']}</p>
                <p><b>Period:</b> {period_display}</p>
            </div>
        </div>
        
        <div class='card'>
            <h3>📅 Activity Heatmap (Last 30 Days)</h3>
            <p style='color:#666;'>Visual representation of daily activity - darker = more activities</p>
            <div style='display:flex; flex-wrap:wrap; gap:5px; margin-top:15px;'>
        """
        
        # Generate heatmap
        today = date.today()
        for i in range(30):
            check_date = today - timedelta(days=29-i)
            activity_count = rep_heatmap.get(check_date, 0) if rep_heatmap else 0
            
            # Determine color intensity
            if activity_count == 0:
                color = "#ebedf0"
            elif activity_count <= 2:
                color = "#c6e48b"
            elif activity_count <= 5:
                color = "#7bc96f"
            elif activity_count <= 10:
                color = "#239a3b"
            else:
                color = "#196127"
            
            # Format date
            date_str = check_date.strftime("%m/%d")
            day_name = check_date.strftime("%a")[0]
            
            body += f"""
            <div style='background:{color}; width:30px; height:30px; border-radius:4px; display:flex; flex-direction:column; align-items:center; justify-content:center; font-size:0.7em; cursor:pointer;' title='{check_date.strftime("%B %d")}: {activity_count} activities'>
                <div style='font-weight:bold;'>{day_name}</div>
                <div style='font-size:0.6em;'>{activity_count}</div>
            </div>
            """
        
        body += """
            </div>
            <div style='margin-top:15px; display:flex; align-items:center; gap:15px;'>
                <span>Less</span>
                <div style='display:flex; gap:3px;'>
                    <div style='width:15px; height:15px; background:#ebedf0; border-radius:2px;'></div>
                    <div style='width:15px; height:15px; background:#c6e48b; border-radius:2px;'></div>
                    <div style='width:15px; height:15px; background:#7bc96f; border-radius:2px;'></div>
                    <div style='width:15px; height:15px; background:#239a3b; border-radius:2px;'></div>
                    <div style='width:15px; height:15px; background:#196127; border-radius:2px;'></div>
                </div>
                <span>More</span>
            </div>
        </div>
        """
    
    body += """
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Performance Dashboard", body=body)


# ---------------------------------------------------------
# SEQUENCE MANAGEMENT
# ---------------------------------------------------------

@app.route("/sequences")
def list_sequences():
    """List all sequences."""
    sequences = session.query(Sequence).order_by(Sequence.created_at.desc()).all()
    
    body = """
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>&lt; Back to Dashboard</a>
        <a class='btn' href='/sequences/new' style='margin-left:10px; background:#28a745;'>➕ Create New Sequence</a>
    </div>
    
    <div class='card'>
        <h3>📧 Outreach Sequences</h3>
        <p>Manage automated email/SMS sequences for leads.</p>
    """
    
    if sequences:
        body += "<table><tr><th>Name</th><th>Steps</th><th>Active</th><th>Auto-Send</th><th>Executions</th><th>Actions</th></tr>"
        for seq in sequences:
            active_badge = "✅ Active" if seq.active else "❌ Inactive"
            auto_badge = "🤖 Auto" if seq.auto_send else "👤 Manual"
            executions_count = len(seq.executions)
            steps_count = len(seq.steps)
            
            body += f"""
            <tr>
                <td><b>{seq.name}</b></td>
                <td>{steps_count} steps</td>
                <td>{active_badge}</td>
                <td>{auto_badge}</td>
                <td>{executions_count}</td>
                <td>
                    <a class='btn' href='/sequences/{seq.id}' style='padding:4px 8px; font-size:0.9em;'>View</a>
                    <a class='btn' href='/sequences/{seq.id}/edit' style='padding:4px 8px; font-size:0.9em; background:#007bff;'>Edit</a>
                </td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No sequences created yet. <a href='/sequences/new'>Create your first sequence</a></p>"
    
    body += """
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Outreach Sequences", body=body)


@app.route("/sequences/new", methods=["GET", "POST"])
@app.route("/sequences/<int:seq_id>/edit", methods=["GET", "POST"])
def edit_sequence(seq_id=None):
    """Create or edit a sequence."""
    sequence = None
    if seq_id:
        sequence = session.query(Sequence).get(seq_id)
        if not sequence:
            return redirect(url_for("list_sequences"))
    
    if request.method == "POST":
        if not sequence:
            sequence = Sequence(
                name=request.form.get("name", ""),
                description=request.form.get("description", ""),
                active=request.form.get("active") == "on",
                auto_send=request.form.get("auto_send") == "on"
            )
            session.add(sequence)
            session.commit()
        else:
            sequence.name = request.form.get("name", sequence.name)
            sequence.description = request.form.get("description", sequence.description)
            sequence.active = request.form.get("active") == "on"
            sequence.auto_send = request.form.get("auto_send") == "on"
        
        # Handle steps
        step_orders = request.form.getlist("step_order[]")
        step_names = request.form.getlist("step_name[]")
        step_types = request.form.getlist("step_type[]")
        step_subjects = request.form.getlist("step_subject[]")
        step_bodies = request.form.getlist("step_body[]")
        step_delays = request.form.getlist("step_delay[]")
        
        # Delete existing steps if editing
        if sequence.id:
            session.query(SequenceStep).filter_by(sequence_id=sequence.id).delete()
        
        # Add new steps
        for i, order in enumerate(step_orders):
            if step_bodies[i].strip():  # Only add if body is not empty
                step = SequenceStep(
                    sequence_id=sequence.id,
                    step_order=int(order),
                    step_name=step_names[i],
                    step_type=step_types[i],
                    subject=step_subjects[i] if step_types[i] == "email" else None,
                    body=step_bodies[i],
                    days_delay=int(step_delays[i]) if step_delays[i] else 0
                )
                session.add(step)
        
        session.commit()
        return redirect(url_for("view_sequence", seq_id=sequence.id))
    
    # Default sequence template
    default_steps = [
        {"name": "Intro Email", "delay": 0, "body": "Hi {{contact_name}},\n\nI wanted to reach out about..."},
        {"name": "Follow-up 1", "delay": 3, "body": "Hi {{contact_name}},\n\nJust following up on my previous email..."},
        {"name": "Follow-up 2", "delay": 7, "body": "Hi {{contact_name}},\n\nI wanted to check in one more time..."},
        {"name": "Last Touch", "delay": 14, "body": "Hi {{contact_name}},\n\nThis will be my last email, but I wanted to..."},
    ]
    
    steps = sequence.steps if sequence else []
    if not steps:
        steps = default_steps
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/sequences'>← Back to Sequences</a>
    </div>
    
    <div class='card'>
        <h3>{'Edit' if sequence else 'Create'} Sequence</h3>
        <form method='POST' id='sequence_form'>
            <div style='display:grid; grid-template-columns:1fr 1fr; gap:15px; margin-bottom:20px;'>
                <div>
                    <p><b>Sequence Name *</b><br>
                    <input type='text' name='name' value='{sequence.name if sequence else ""}' required style='width:100%; padding:8px;'></p>
                    
                    <p><b>Description</b><br>
                    <textarea name='description' rows='3' style='width:100%; padding:8px;'>{sequence.description if sequence else ""}</textarea></p>
                </div>
                <div>
                    <p>
                        <label><input type='checkbox' name='active' {'checked' if not sequence or sequence.active else ''}> Active</label><br>
                        <label><input type='checkbox' name='auto_send' {'checked' if not sequence or sequence.auto_send else ''}> Auto-Send (otherwise manual trigger)</label>
                    </p>
                </div>
            </div>
            
            <h4>Sequence Steps</h4>
            <div id='steps_container'>
    """
    
    for i, step in enumerate(steps):
        step_name = step.step_name if hasattr(step, 'step_name') else step.get('name', '')
        step_type = step.step_type if hasattr(step, 'step_type') else 'email'
        step_subject = step.subject if hasattr(step, 'subject') else ''
        step_body = step.body if hasattr(step, 'body') else step.get('body', '')
        step_delay = step.days_delay if hasattr(step, 'days_delay') else step.get('delay', 0)
        
        body += f"""
            <div class='card' style='margin-bottom:15px; background:#f5f5f5;'>
                <h4>Step {i+1}</h4>
                <input type='hidden' name='step_order[]' value='{i+1}'>
                <p><b>Step Name</b><br>
                <input type='text' name='step_name[]' value='{step_name}' style='width:100%; padding:8px;'></p>
                <p><b>Type</b><br>
                <select name='step_type[]' style='width:100%; padding:8px;'>
                    <option value='email' {'selected' if step_type == 'email' else ''}>Email</option>
                    <option value='sms' {'selected' if step_type == 'sms' else ''}>SMS</option>
                </select></p>
                <p><b>Days Delay</b> (days after previous step)<br>
                <input type='number' name='step_delay[]' value='{step_delay}' min='0' style='width:100%; padding:8px;'></p>
                <p><b>Subject</b> (for emails)<br>
                <input type='text' name='step_subject[]' value='{step_subject}' style='width:100%; padding:8px;'></p>
                <p><b>Body</b><br>
                <textarea name='step_body[]' rows='5' style='width:100%; padding:8px;'>{step_body}</textarea></p>
            </div>
        """
    
    body += """
            </div>
            <button type='button' class='btn' onclick='addStep()' style='background:#007bff; margin-bottom:15px;'>➕ Add Step</button>
            <br>
            <button type='submit' class='btn' style='background:#28a745;'>Save Sequence</button>
        </form>
    </div>
    
    <script>
        let stepCount = """ + str(len(steps)) + """;
        function addStep() {
            stepCount++;
            const container = document.getElementById('steps_container');
            const stepDiv = document.createElement('div');
            stepDiv.className = 'card';
            stepDiv.style.marginBottom = '15px';
            stepDiv.style.background = '#f5f5f5';
            stepDiv.innerHTML = `
                <h4>Step ${stepCount}</h4>
                <input type='hidden' name='step_order[]' value='${stepCount}'>
                <p><b>Step Name</b><br>
                <input type='text' name='step_name[]' style='width:100%; padding:8px;'></p>
                <p><b>Type</b><br>
                <select name='step_type[]' style='width:100%; padding:8px;'>
                    <option value='email'>Email</option>
                    <option value='sms'>SMS</option>
                </select></p>
                <p><b>Days Delay</b><br>
                <input type='number' name='step_delay[]' value='0' min='0' style='width:100%; padding:8px;'></p>
                <p><b>Subject</b> (for emails)<br>
                <input type='text' name='step_subject[]' style='width:100%; padding:8px;'></p>
                <p><b>Body</b><br>
                <textarea name='step_body[]' rows='5' style='width:100%; padding:8px;'></textarea></p>
                <button type='button' class='btn' onclick='this.parentElement.remove()' style='background:#dc3545;'>Remove</button>
            `;
            container.appendChild(stepDiv);
        }
    </script>
    """
    
    return render_template_string(BASE_HTML, title=f"{'Edit' if sequence else 'Create'} Sequence", body=body)


@app.route("/sequences/<int:seq_id>")
def view_sequence(seq_id):
    """View sequence details and executions."""
    sequence = session.query(Sequence).get(seq_id)
    if not sequence:
        return redirect(url_for("list_sequences"))
    
    executions = session.query(SequenceExecution).filter_by(sequence_id=seq_id).order_by(SequenceExecution.started_at.desc()).limit(50).all()
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/sequences'>← Back to Sequences</a>
        <a class='btn' href='/sequences/{seq_id}/edit' style='margin-left:10px;'>✏️ Edit</a>
    </div>
    
    <div class='card'>
        <h3>{sequence.name}</h3>
        <p>{sequence.description or 'No description'}</p>
        <p><b>Status:</b> {'✅ Active' if sequence.active else '❌ Inactive'} | 
           <b>Mode:</b> {'🤖 Auto-Send' if sequence.auto_send else '👤 Manual Trigger'}</p>
    </div>
    
    <div class='card'>
        <h3>Sequence Steps ({len(sequence.steps)})</h3>
        <table>
            <tr><th>Order</th><th>Name</th><th>Type</th><th>Delay</th><th>Subject</th></tr>
    """
    
    for step in sequence.steps:
        body += f"""
        <tr>
            <td>{step.step_order}</td>
            <td><b>{step.step_name or 'Unnamed'}</b></td>
            <td>{step.step_type}</td>
            <td>{step.days_delay} days</td>
            <td>{step.subject or '-'}</td>
        </tr>
        """
    
    body += """
        </table>
    </div>
    
    <div class='card'>
        <h3>Active Executions ({len(executions)})</h3>
    """
    
    if executions:
        body += "<table><tr><th>Lead</th><th>Started</th><th>Current Step</th><th>Status</th><th>Actions</th></tr>"
        for exec in executions:
            status = "⏸️ Paused" if exec.paused else "🛑 Stopped" if exec.stopped else "▶️ Active" if not exec.completed_at else "✅ Completed"
            body += f"""
            <tr>
                <td><a href='/lead/{exec.lead_id}'>{exec.lead.business_name or 'N/A'}</a></td>
                <td>{exec.started_at.strftime('%Y-%m-%d')}</td>
                <td>{exec.current_step} / {len(sequence.steps)}</td>
                <td>{status}</td>
                <td>
                    <a class='btn' href='/sequences/exec/{exec.id}' style='padding:4px 8px; font-size:0.9em;'>View</a>
                </td>
            </tr>
            """
        body += "</table>"
    else:
        body += "<p>No active executions. Assign this sequence to leads to start.</p>"
    
    body += """
    </div>
    """
    
    return render_template_string(BASE_HTML, title=f"Sequence: {sequence.name}", body=body)


@app.route("/sequences/assign/<int:lead_id>", methods=["GET", "POST"])
def assign_sequence(lead_id):
    """Assign a sequence to a lead."""
    lead = session.query(Lead).get(lead_id)
    if not lead:
        return redirect(url_for("dashboard"))
    
    if request.method == "POST":
        sequence_id = request.form.get("sequence_id")
        if sequence_id:
            # Check if already assigned
            existing = session.query(SequenceExecution).filter_by(
                lead_id=lead_id,
                sequence_id=sequence_id,
                stopped=False
            ).first()
            
            if not existing:
                execution = SequenceExecution(
                    sequence_id=int(sequence_id),
                    lead_id=lead_id,
                    started_at=datetime.utcnow()
                )
                session.add(execution)
                session.commit()
                
                # If auto-send, process immediately
                sequence = session.query(Sequence).get(sequence_id)
                if sequence and sequence.auto_send:
                    process_sequences(session)
            
            return redirect(url_for("lead_detail", lead_id=lead_id))
    
    sequences = session.query(Sequence).filter_by(active=True).all()
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/lead/{lead_id}'>← Back to Lead</a>
    </div>
    
    <div class='card'>
        <h3>Assign Sequence to {lead.business_name or 'Lead'}</h3>
        <form method='POST'>
            <p><b>Select Sequence:</b></p>
            <select name='sequence_id' required style='width:100%; padding:8px;'>
                <option value=''>Choose a sequence...</option>
    """
    
    for seq in sequences:
        body += f"<option value='{seq.id}'>{seq.name} ({'Auto' if seq.auto_send else 'Manual'})</option>"
    
    body += """
            </select>
            <br><br>
            <button class='btn' type='submit' style='background:#28a745;'>Assign Sequence</button>
        </form>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Assign Sequence", body=body)


@app.route("/sequences/process", methods=["GET", "POST"])
def process_sequences_route():
    """Manually trigger sequence processing."""
    processed = process_sequences(session)
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/sequences'>← Back to Sequences</a>
    </div>
    
    <div class='card'>
        <h3>🤖 Sequence Processing Results</h3>
        <p><b>Processed {len(processed)} sequence steps:</b></p>
    """
    
    if processed:
        body += "<ul>"
        for item in processed:
            body += f"<li>Sent '{item['step']}' to <b>{item['lead_name']}</b> (Sequence: {item['sequence']})</li>"
        body += "</ul>"
    else:
        body += "<p>No sequence steps ready to send at this time.</p>"
    
    body += """
        <br>
        <a class='btn' href='/sequences'>Back to Sequences</a>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Process Sequences", body=body)


@app.route("/sequences/track/<int:seq_log_id>", methods=["GET", "POST"])
def track_sequence_email(seq_log_id):
    """Email tracking endpoint for sequences."""
    event_type = request.args.get('event', 'open')
    count = request.args.get('count', '1')
    
    try:
        count = int(count)
    except (ValueError, TypeError):
        count = 1
    
    success = update_sequence_email_tracking(session, seq_log_id, event_type, count)
    
    if success and event_type == 'open':
        # Return 1x1 pixel image
        return app.response_class(
            response=b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xdb\x00\x00\x00\x00IEND\xaeB`\x82',
            mimetype='image/png'
        )
    else:
        return "OK" if success else "Error", 200 if success else 404


# ---------------------------------------------------------
# EMAIL TEMPLATE MANAGEMENT
# ---------------------------------------------------------

@app.route("/templates")
def list_templates():
    """List all email templates."""
    templates = session.query(EmailTemplate).order_by(EmailTemplate.category, EmailTemplate.name).all()
    
    body = """
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>← Back to Dashboard</a>
        <a class='btn' href='/templates/new' style='margin-left:10px; background:#28a745;'>+ New Template</a>
    </div>
    
    <div class='card'>
        <h3>📧 Email Templates</h3>
        <p>Manage email templates for automated outreach. Templates support variables like {business_name}, {contact_name}, {first_name}, {industry}, {rep_name}, etc.</p>
        
        <table>
            <tr>
                <th>Name</th>
                <th>Category</th>
                <th>Subject</th>
                <th>Usage</th>
                <th>Default</th>
                <th>Actions</th>
            </tr>
    """
    
    for template in templates:
        default_badge = "<span class='badge badge-success'>Default</span>" if template.is_default else ""
        body += f"""
        <tr>
            <td><b>{template.name}</b></td>
            <td>{template.category or 'General'}</td>
            <td>{template.subject[:50]}{'...' if len(template.subject) > 50 else ''}</td>
            <td>{template.usage_count}</td>
            <td>{default_badge}</td>
            <td>
                <a href='/templates/{template.id}/edit' class='btn' style='padding:4px 8px; font-size:11px;'>Edit</a>
                <a href='/templates/{template.id}/preview' class='btn' style='padding:4px 8px; font-size:11px; background:#007bff;'>Preview</a>
            </td>
        </tr>
        """
    
    body += """
        </table>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Email Templates", body=body)


@app.route("/templates/new", methods=["GET", "POST"])
@app.route("/templates/<int:template_id>/edit", methods=["GET", "POST"])
def edit_template(template_id=None):
    """Create or edit email template."""
    template = None
    if template_id:
        template = session.query(EmailTemplate).get(template_id)
        if not template:
            return redirect('/templates')
    
    if request.method == "POST":
        if template:
            template.name = request.form.get("name", "")
            template.category = request.form.get("category", "")
            template.subject = request.form.get("subject", "")
            template.body = request.form.get("body", "")
            template.is_default = request.form.get("is_default") == "on"
            template.updated_at = datetime.utcnow()
        else:
            template = EmailTemplate(
                name=request.form.get("name", ""),
                category=request.form.get("category", ""),
                subject=request.form.get("subject", ""),
                body=request.form.get("body", ""),
                is_default=request.form.get("is_default") == "on"
            )
            session.add(template)
        
        if not safe_commit(session):
            return render_template_string(BASE_HTML, title="Error", 
                body="<div class='card'><h3>Error</h3><p>Failed to save template.</p><a href='/templates' class='btn'>Go Back</a></div>")
        
        return redirect('/templates')
    
    categories = ["intro", "follow_up", "value_prop", "meeting", "final_follow_up", "objection_handling", "other"]
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/templates'>← Back to Templates</a>
    </div>
    
    <div class='card'>
        <h3>{'Edit' if template else 'Create'} Email Template</h3>
        <form method='POST'>
            <p><b>Template Name *</b><br>
            <input type='text' name='name' value='{template.name if template else ''}' required style='width:100%; padding:8px;'></p>
            
            <p><b>Category</b><br>
            <select name='category' style='width:100%; padding:8px;'>
                <option value=''>Select Category</option>
    """
    
    for cat in categories:
        selected = 'selected' if template and template.category == cat else ''
        body += f"<option value='{cat}' {selected}>{cat.replace('_', ' ').title()}</option>"
    
    body += f"""
            </select></p>
            
            <p><b>Subject *</b><br>
            <input type='text' name='subject' value='{template.subject if template else ''}' required style='width:100%; padding:8px;' placeholder='e.g., Quick introduction - {{business_name}}'></p>
            
            <p><b>Email Body *</b><br>
            <textarea name='body' rows='15' required style='width:100%; padding:8px;' placeholder='Use variables: {{business_name}}, {{contact_name}}, {{first_name}}, {{industry}}, {{rep_name}}, {{company_name}}, {{date}}'>{template.body if template else ''}</textarea></p>
            
            <p>
                <input type='checkbox' name='is_default' id='is_default' {'checked' if template and template.is_default else ''}>
                <label for='is_default'><b>Set as default template for this category</b></label>
            </p>
            
            <p><small>Available variables: {{business_name}}, {{contact_name}}, {{first_name}}, {{industry}}, {{rep_name}}, {{company_name}}, {{date}}, {{time}}</small></p>
            
            <button class='btn' type='submit'>Save Template</button>
            <a class='btn btn-secondary' href='/templates' style='margin-left:10px;'>Cancel</a>
        </form>
    </div>
    """
    
    return render_template_string(BASE_HTML, title=f"{'Edit' if template else 'Create'} Template", body=body)


@app.route("/emails/pending")
def pending_emails():
    """Show all pending emails waiting for review/approval."""
    rep_filter = request.args.get('rep', '')
    
    query = session.query(GeneratedEmail).filter_by(status="pending_review")
    
    if rep_filter:
        # Filter by rep's leads
        rep_leads = session.query(Lead).filter_by(assigned_rep=rep_filter).all()
        lead_ids = [lead.id for lead in rep_leads]
        if lead_ids:
            query = query.filter(GeneratedEmail.lead_id.in_(lead_ids))
        else:
            query = query.filter(False)  # No leads for this rep
    
    pending = query.order_by(GeneratedEmail.generated_at.desc()).all()
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/'>← Back to Dashboard</a>
        <a class='btn' href='/emails/generate' style='margin-left:10px; background:#28a745;'>🤖 Auto-Generate Emails</a>
    </div>
    
    <div class='card'>
        <h3>📧 Pending Email Review ({len(pending)} emails)</h3>
        <p>Review and approve auto-generated emails before sending.</p>
    """
    
    if pending:
        for email in pending:
            lead = email.lead
            template = email.template
            body += f"""
        <div class='card' style='margin-bottom:15px; border-left:4px solid #667eea;'>
            <div style='display:flex; justify-content:space-between; align-items:start;'>
                <div style='flex:1;'>
                    <h4>{lead.business_name if lead else 'Unknown'}</h4>
                    <p><b>To:</b> {lead.email if lead else 'N/A'} | <b>Template:</b> {template.name if template else 'N/A'}</p>
                    <p><b>Subject:</b> {email.subject}</p>
                    <div style='background:#f5f5f5; padding:15px; border-radius:8px; margin:10px 0; max-height:200px; overflow-y:auto;'>
                        <pre style='white-space:pre-wrap; font-family:inherit; margin:0;'>{email.body}</pre>
                    </div>
                    <p><small>Generated: {email.generated_at.strftime('%Y-%m-%d %H:%M') if email.generated_at else 'N/A'}</small></p>
                </div>
                <div style='margin-left:20px; display:flex; flex-direction:column; gap:8px;'>
                    <a href='/emails/{email.id}/approve' class='btn btn-success' style='padding:8px 16px;'>✓ Approve & Send</a>
                    <a href='/emails/{email.id}/edit' class='btn' style='padding:8px 16px;'>✏️ Edit</a>
                    <a href='/emails/{email.id}/reject' class='btn btn-danger' style='padding:8px 16px;'>✗ Reject</a>
                </div>
            </div>
        </div>
        """
    else:
        body += "<p>No pending emails. Use 'Auto-Generate Emails' to create emails for your leads.</p>"
    
    body += """
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Pending Emails", body=body)


@app.route("/emails/generate", methods=["GET", "POST"])
def generate_emails():
    """Auto-generate emails for workflow."""
    if request.method == "POST":
        rep_name = request.form.get("rep_name", "")
        if not rep_name:
            return redirect('/emails/generate')
        
        generated = auto_generate_emails_for_workflow(session, rep_name)
        
        body = f"""
        <div style='margin-bottom:20px;'>
            <a class='btn' href='/emails/pending'>← Back to Pending Emails</a>
        </div>
        
        <div class='card'>
            <h3>✅ Email Generation Complete</h3>
            <p><b>Generated {len(generated)} emails</b> for {rep_name}'s workflow.</p>
            <p>These emails are now pending review. Go to <a href='/emails/pending'>Pending Emails</a> to review and send them.</p>
            <a href='/emails/pending' class='btn'>Review Pending Emails</a>
        </div>
        """
        return render_template_string(BASE_HTML, title="Emails Generated", body=body)
    
    # Get all reps
    all_leads = session.query(Lead).all()
    reps = sorted(list(set(lead.assigned_rep for lead in all_leads if lead.assigned_rep)))
    
    body = """
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/emails/pending'>← Back to Pending Emails</a>
    </div>
    
    <div class='card'>
        <h3>🤖 Auto-Generate Emails</h3>
        <p>Generate personalized emails for all leads in a rep's workflow based on their status and templates.</p>
        <form method='POST'>
            <p><b>Select Rep:</b><br>
            <select name='rep_name' required style='width:100%; max-width:400px; padding:10px;'>
                <option value=''>Select Rep</option>
    """
    
    for rep in reps:
        body += f"<option value='{rep}'>{rep}</option>"
    
    body += """
            </select></p>
            <button class='btn btn-success' type='submit'>Generate Emails</button>
        </form>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Generate Emails", body=body)


@app.route("/emails/<int:email_id>/approve", methods=["POST"])
def approve_email(email_id):
    """Approve and send an email."""
    email = session.query(GeneratedEmail).get(email_id)
    if not email:
        return redirect('/emails/pending')
    
    # Create log entry
    log = Log(
        lead_id=email.lead_id,
        activity_type="Email",
        outcome="Sent",
        notes=f"Sent email: {email.subject}",
        email_subject=email.subject,
        automation_triggered=False
    )
    session.add(log)
    session.commit()
    
    # Update email status
    email.status = "sent"
    email.reviewed_by = email.lead.assigned_rep if email.lead else None
    email.reviewed_at = datetime.utcnow()
    email.sent_at = datetime.utcnow()
    email.log_id = log.id
    
    # Update lead
    if email.lead:
        email.lead.last_activity = datetime.utcnow()
        if email.lead.status == "Not Contacted":
            email.lead.status = "Attempted"
    
    if not safe_commit(session):
        return redirect('/emails/pending')
    
    # In a real system, you would actually send the email here
    # For now, we just mark it as sent
    
    return redirect('/emails/pending')


@app.route("/emails/<int:email_id>/edit", methods=["GET", "POST"])
def edit_generated_email(email_id):
    """Edit a generated email before sending."""
    email = session.query(GeneratedEmail).get(email_id)
    if not email:
        return redirect('/emails/pending')
    
    if request.method == "POST":
        email.subject = request.form.get("subject", "")
        email.body = request.form.get("body", "")
        if not safe_commit(session):
            return redirect('/emails/pending')
        return redirect('/emails/pending')
    
    body = f"""
    <div style='margin-bottom:20px;'>
        <a class='btn' href='/emails/pending'>← Back to Pending Emails</a>
    </div>
    
    <div class='card'>
        <h3>✏️ Edit Email</h3>
        <p><b>To:</b> {email.lead.email if email.lead else 'N/A'} ({email.lead.business_name if email.lead else 'Unknown'})</p>
        <form method='POST'>
            <p><b>Subject:</b><br>
            <input type='text' name='subject' value='{email.subject}' required style='width:100%; padding:8px;'></p>
            
            <p><b>Body:</b><br>
            <textarea name='body' rows='15' required style='width:100%; padding:8px;'>{email.body}</textarea></p>
            
            <button class='btn' type='submit'>Save Changes</button>
            <a class='btn btn-success' href='/emails/{email_id}/approve' style='margin-left:10px;'>Save & Send</a>
            <a class='btn btn-secondary' href='/emails/pending' style='margin-left:10px;'>Cancel</a>
        </form>
    </div>
    """
    
    return render_template_string(BASE_HTML, title="Edit Email", body=body)


@app.route("/emails/<int:email_id>/reject", methods=["POST"])
def reject_email(email_id):
    """Reject a generated email."""
    email = session.query(GeneratedEmail).get(email_id)
    if email:
        email.status = "rejected"
        email.reviewed_at = datetime.utcnow()
        safe_commit(session)
    
    return redirect('/emails/pending')


# ---------------------------------------------------------
# START
# ---------------------------------------------------------

if __name__ == "__main__":
    # Run on network interface to be accessible at 10.0.0.48
    # Set FLASK_DEBUG=true environment variable to enable debug mode
    app.run(host='0.0.0.0', port=5000, debug=DEBUG_MODE)
