from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
import datetime
from cryptography.fernet import Fernet

db = SQLAlchemy()

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    is_active = db.Column(db.Boolean, default=True, index=True)
    telegram_username = db.Column(db.String(120), nullable=True)
    spam_monitor_active = db.Column(db.Boolean, default=False, index=True)
    spam_sender_names = db.Column(db.Text, default="")
    selected_email_account = db.Column(db.Integer, nullable=True, index=True)  # Track which email account to monitor
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    
    email_accounts = db.relationship('EmailAccount', backref='user', lazy=True)
    
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
        
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class EmailAccount(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    email_address = db.Column(db.String(120), nullable=False)
    password = db.Column(db.String(255), nullable=False)  # Encrypted
    imap_server = db.Column(db.String(120), default='imap.gmail.com')
    imap_port = db.Column(db.Integer, default=993)
    use_ssl = db.Column(db.Boolean, default=True)
    is_active = db.Column(db.Boolean, default=True, index=True)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)

class EmailAccountShare(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    email_account_id = db.Column(db.Integer, db.ForeignKey('email_account.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    shared_by_admin_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    can_read = db.Column(db.Boolean, default=True)
    can_delete = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.datetime.utcnow)
    
    # Relationships
    email_account = db.relationship('EmailAccount', backref='shares')
    user = db.relationship('User', foreign_keys=[user_id], backref='shared_accounts')
    shared_by_admin = db.relationship('User', foreign_keys=[shared_by_admin_id])
    
    # For encryption/decryption of password
    @property
    def decrypted_password(self):
        try:
            key = Fernet.generate_key()  # In production, use a fixed key from environment variables
            cipher_suite = Fernet(key)
            return cipher_suite.decrypt(self.password.encode()).decode()
        except:
            return self.password  # Fallback if decryption fails