from flask import Flask, render_template, request, jsonify, session, redirect, url_for, g
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from models import db, User, EmailAccount, EmailAccountShare
import imaplib
import email
from email.header import decode_header
import json
import re
from datetime import datetime
import os
import threading
import time
import sqlite3
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from models import db, User, EmailAccount, EmailAccountShare  # Add EmailAccountShare

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'd98dfe9ffc50a1bbc07f7cf350c645bd15c95f31f78c08be')

# Database configuration
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///email_client.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Please log in to access this page.'

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


@app.teardown_request
def _close_imap(exception=None):
    close_cached_imap()

def connect_to_email(email_address, password, imap_server='imap.gmail.com', imap_port=993, use_ssl=True):
    try:
        if use_ssl:
            mail = imaplib.IMAP4_SSL(imap_server, imap_port)
        else:
            mail = imaplib.IMAP4(imap_server, imap_port)
            mail.starttls()
        
        mail.login(email_address, password)
        return mail, None
    except Exception as e:
        return None, str(e)


def get_cached_imap(email_address, password, imap_server='imap.gmail.com', imap_port=993, use_ssl=True):
    """Get or reuse an IMAP connection for the current request.

    Avoids re-logging in on every IMAP operation within the same request.
    The connection is stored on Flask's ``g`` object and is request-scoped.
    """
    key = f"{email_address}:{imap_server}:{imap_port}:{use_ssl}"

    if getattr(g, 'imap_conn', None) is not None and getattr(g, 'imap_key', None) == key:
        try:
            g.imap_conn.noop()
            return g.imap_conn, None
        except Exception:
            try:
                g.imap_conn.logout()
            except Exception:
                pass
            g.imap_conn = None
            g.imap_key = None

    mail, error = connect_to_email(email_address, password, imap_server, imap_port, use_ssl)
    if not error:
        g.imap_conn = mail
        g.imap_key = key
    return mail, error


def close_cached_imap():
    """Close the cached IMAP connection at the end of a request."""
    conn = getattr(g, 'imap_conn', None)
    if conn is not None:
        try:
            conn.logout()
        except Exception:
            pass
        g.imap_conn = None
        g.imap_key = None

def get_email_folders(mail):
    try:
        status, folders = mail.list()
        if status != 'OK':
            return [], "Failed to fetch folders"
        
        folder_list = []
        for folder in folders:
            if isinstance(folder, bytes):
                folder_str = folder.decode('utf-8')
            else:
                folder_str = str(folder)
            
            parts = folder_str.split(' "/" ')
            if len(parts) > 1:
                folder_name = parts[1].strip('"')
            else:
                folder_name = folder_str.split('"')[-2] if '"' in folder_str else folder_str
            
            folder_list.append(folder_name)
        
        return folder_list, None
    except Exception as e:
        return [], str(e)

def parse_fetch_response(msg_data):
    """Return (message-id, payload) pairs from an IMAP FETCH response."""
    fetch_items = []
    for response_item in msg_data:
        if not isinstance(response_item, tuple) or len(response_item) < 2:
            continue

        metadata = response_item[0]
        payload = response_item[1]

        if isinstance(payload, dict):
            payload = payload.get(b'RFC822') or payload.get('RFC822')

        if not payload:
            continue

        message_id = b''
        if isinstance(metadata, bytes):
            message_id = metadata.split(b' ', 1)[0]
        elif isinstance(metadata, str):
            message_id = metadata.split(' ', 1)[0].encode('utf-8')

        fetch_items.append((message_id, payload))

    return fetch_items

def fetch_emails(mail, folder="INBOX", page=1, per_page=20):
    try:
        mail.select(folder)
        status, messages = mail.search(None, 'ALL')
        email_ids = messages[0].split()
        
        if not email_ids:
            return [], 0, 0, None
        
        email_ids = [int(id) for id in email_ids]
        email_ids.sort(reverse=True)
        
        total_emails = len(email_ids)
        total_pages = (total_emails + per_page - 1) // per_page
        
        start_idx = (page - 1) * per_page
        end_idx = start_idx + per_page
        start_idx = max(0, min(start_idx, total_emails))
        end_idx = max(0, min(end_idx, total_emails))
        
        page_email_ids = email_ids[start_idx:end_idx]
        if not page_email_ids:
            return [], 0, 0, None
        
        # Fetch only list fields; the full body is fetched when the message is opened.
        id_set = ','.join(str(eid) for eid in page_email_ids)
        status, msg_data = mail.fetch(
            id_set,
            '(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])'
        )
        
        if status != 'OK':
            return [], 0, 0, 'Failed to fetch emails'
        
        emails = []
        fetch_items = parse_fetch_response(msg_data)
        
        for msg_id_bytes, raw_email_bytes in fetch_items:
            email_id = msg_id_bytes.decode() if isinstance(msg_id_bytes, bytes) else str(msg_id_bytes)
            msg = email.message_from_bytes(raw_email_bytes)
            
            subject = "(No Subject)"
            if msg["Subject"]:
                try:
                    subject_header = decode_header(msg["Subject"])
                    subject_parts = []
                    for part, encoding in subject_header:
                        if isinstance(part, bytes):
                            if encoding:
                                subject_parts.append(part.decode(encoding))
                            else:
                                subject_parts.append(part.decode('utf-8', errors='replace'))
                        else:
                            subject_parts.append(part)
                    subject = ''.join(subject_parts)
                except Exception:
                    subject = "(Unable to decode subject)"
            
            from_ = "Unknown Sender"
            if msg.get("From"):
                try:
                    from_header = decode_header(msg.get("From"))
                    from_parts = []
                    for part, encoding in from_header:
                        if isinstance(part, bytes):
                            if encoding:
                                from_parts.append(part.decode(encoding))
                            else:
                                from_parts.append(part.decode('utf-8', errors='replace'))
                        else:
                            from_parts.append(part)
                    from_ = ''.join(from_parts)
                except Exception:
                    from_ = "(Unable to decode sender)"
            
            date = msg.get("Date", "Unknown Date")
            
            emails.append({
                'id': str(email_id),
                'subject': subject,
                'from': from_,
                'date': date,
                'body_preview': 'Open to read message',
                'folder': folder
            })
        
        return emails, total_pages, total_emails, None
        
    except Exception as e:
        return None, 0, 0, str(e)
    
class SpamMonitor:
    def __init__(self):
        self.running = False
        self.thread = None
    
    def start_monitoring(self):
        """Start the spam monitoring background thread"""
        if self.running:
            return
        
        self.running = True
        self.thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.thread.start()
        print("Spam monitoring started")
    
    def stop_monitoring(self):
        """Stop the spam monitoring"""
        self.running = False
        if self.thread:
            self.thread.join(timeout=5)
        print("Spam monitoring stopped")
    
    def _monitor_loop(self):
        """Main monitoring loop"""
        while self.running:
            try:
                self.check_all_active_monitors()
                # Check every 5 minutes
                time.sleep(300)
            except Exception as e:
                print(f"Monitoring error: {e}")
                time.sleep(60)  # Wait 1 minute on error
    
    def check_all_active_monitors(self):
        """Check spam for all users with active monitoring (parallel)"""
        with app.app_context():
            active_users = User.query.filter_by(
                spam_monitor_active=True, 
                is_active=True
            ).all()
            
            # Filter users with required settings
            valid_users = [
                u for u in active_users 
                if u.telegram_username and u.selected_email_account
            ]
            
            if not valid_users:
                return
            
            # Check users in parallel to avoid sequential IMAP bottlenecks
            with ThreadPoolExecutor(max_workers=5) as executor:
                futures = {executor.submit(self.check_user_spam, user): user for user in valid_users}
                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception as e:
                        user = futures[future]
                        print(f"Error checking spam for {user.username}: {e}")

    def check_user_spam(self, user):
        """Check spam for a specific user"""
        try:
            email_account = EmailAccount.query.filter_by(
                id=user.selected_email_account, 
                user_id=user.id,
                is_active=True
            ).first()
            
            if not email_account:
                return
            
            # Connect to email
            mail, error = get_cached_imap(
                email_account.email_address,
                email_account.password,
                email_account.imap_server,
                email_account.imap_port,
                email_account.use_ssl
            )
            
            if error:
                print(f"Email connection failed for {user.username}: {error}")
                return
            
            # Find spam folder
            spam_folder = self.find_spam_folder(mail)
            if not spam_folder:
                try:
                    mail.logout()
                except:
                    pass
                return
            
            # Get recent spam emails
            mail.select(spam_folder)
            status, messages = mail.search(None, "ALL")
            if status != "OK":
                try:
                    mail.logout()
                except:
                    pass
                return
            
            email_ids = messages[0].split()[-10:]  # Check last 10 emails
            if not email_ids:
                try:
                    mail.logout()
                except:
                    pass
                return
            
            # Batch fetch all spam emails at once
            id_set = ','.join(eid.decode() if isinstance(eid, bytes) else str(eid) for eid in email_ids)
            status, msg_data = mail.fetch(id_set, '(RFC822)')
            
            # Get monitored sender names
            monitored_senders = [s.strip().lower() for s in user.spam_sender_names.split('\n') if s.strip()]
            
            if status == 'OK':
                for _, raw_email_bytes in parse_fetch_response(msg_data):
                    if not self.running:
                        break
                    msg = email.message_from_bytes(raw_email_bytes)
                    sender = msg.get("From", "")

                    for monitored_sender in monitored_senders:
                        if monitored_sender.lower() in sender.lower():
                            self.send_telegram_alert(user, sender, "unknown")
                            break
            
            try:
                mail.logout()
            except:
                pass
            
        except Exception as e:
            print(f"Error checking spam for {user.username}: {e}")

    def find_spam_folder(self, mail):
        """Find the spam folder in the email account"""
        spam_folders = ['Junk', 'Spam', 'Bulk Mail', '[Gmail]/Spam']
        for folder in spam_folders:
            try:
                mail.select(folder)
                return folder
            except:
                continue
        return None

    def check_single_email(self, mail, email_id, folder, user):
        """Check a single email for monitored senders"""
        try:
            status, msg_data = mail.fetch(email_id, '(RFC822)')
            if status != 'OK':
                return
            
            msg = email.message_from_bytes(msg_data[0][1])
            sender = msg.get("From", "")
            
            # Check if sender matches any monitored names
            monitored_senders = [s.strip().lower() for s in user.spam_sender_names.split('\n') if s.strip()]
            
            for monitored_sender in monitored_senders:
                if monitored_sender.lower() in sender.lower():
                    self.send_telegram_alert(user, sender, email_id)
                    break  # Only send one alert per email
                    
        except Exception as e:
            print(f"Error checking email {email_id}: {e}")

    def send_telegram_alert(self, user, sender, email_id):
        """Send Telegram alert for spam detection"""
        try:
            message = f"🚨 SPAM ALERT 🚨\n\nPotential spam detected from: {sender}\nUser: {user.username}\nTime: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            
            # URL encode the message
            import urllib.parse
            encoded_message = urllib.parse.quote(message)
            
            call_url = f"http://api.callmebot.com/start.php?user=@{user.telegram_username}&text={encoded_message}&lang=en-GB-Standard-B"
            
            response = requests.get(call_url, timeout=10)
            
            if response.status_code == 200:
                print(f"Spam alert sent to {user.telegram_username} for email {email_id}")
            else:
                print(f"Failed to send alert to {user.telegram_username}")
                
        except Exception as e:
            print(f"Error sending Telegram alert: {e}")

# Global spam monitor instance
spam_monitor = SpamMonitor()

def start_background_monitoring():
    """Start background monitoring when app starts"""
    with app.app_context():
        # Check if any users have monitoring enabled and start if needed
        active_monitors = User.query.filter_by(spam_monitor_active=True).count()
        if active_monitors > 0:
            spam_monitor.start_monitoring()

@app.route('/admin/email_accounts/<int:account_id>/share', methods=['POST'])
@login_required
def share_email_account(account_id):
    """Share an email account with users (Admin only)"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized - Admin access required'}), 403
    
    data = request.get_json()
    user_ids = data.get('user_ids', [])
    permissions = data.get('permissions', {})
    
    email_account = EmailAccount.query.get_or_404(account_id)
    
    try:
        shared_accounts = []
        for user_id in user_ids:
            # Check if already shared
            existing_share = EmailAccountShare.query.filter_by(
                email_account_id=account_id,
                user_id=user_id
            ).first()
            
            if not existing_share:
                share = EmailAccountShare(
                    email_account_id=account_id,
                    user_id=user_id,
                    shared_by_admin_id=current_user.id,
                    can_read=permissions.get('can_read', True),
                    can_delete=permissions.get('can_delete', False)
                )
                db.session.add(share)
                shared_accounts.append(user_id)
        
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': f'Email account shared with {len(shared_accounts)} users',
            'shared_count': len(shared_accounts)
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/admin/email_accounts/<int:account_id>/shared_users')
@login_required
def get_shared_users(account_id):
    """Get users that an email account is shared with (Admin only)"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized - Admin access required'}), 403
    
    email_account = EmailAccount.query.get_or_404(account_id)
    
    shares = EmailAccountShare.query.filter_by(email_account_id=account_id).all()
    
    return jsonify({
        'shared_users': [{
            'id': share.user.id,
            'username': share.user.username,
            'email': share.user.email,
            'can_read': share.can_read,
            'can_delete': share.can_delete,
            'shared_at': share.created_at.isoformat(),
            'shared_by': share.shared_by_admin.username
        } for share in shares]
    })

@app.route('/admin/email_accounts/<int:account_id>/unshare', methods=['POST'])
@login_required
def unshare_email_account(account_id):
    """Remove sharing from users (Admin only)"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized - Admin access required'}), 403
    
    data = request.get_json()
    user_ids = data.get('user_ids', [])
    
    try:
        removed_count = 0
        for user_id in user_ids:
            share = EmailAccountShare.query.filter_by(
                email_account_id=account_id,
                user_id=user_id
            ).first()
            
            if share:
                db.session.delete(share)
                removed_count += 1
        
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': f'Sharing removed for {removed_count} users'
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/shared_email_accounts')
@login_required
def get_shared_email_accounts():
    """Get email accounts shared with current user"""
    shared_accounts = EmailAccountShare.query.filter_by(user_id=current_user.id).all()
    
    return jsonify({
        'shared_accounts': [{
            'id': share.email_account.id,
            'email_address': share.email_account.email_address,
            'imap_server': share.email_account.imap_server,
            'imap_port': share.email_account.imap_port,
            'use_ssl': share.email_account.use_ssl,
            'owner_username': share.email_account.user.username,
            'can_read': share.can_read,
            'can_delete': share.can_delete,
            'shared_at': share.created_at.isoformat()
        } for share in shared_accounts]
    })
    

@app.route('/spam_monitor')
@login_required
def spam_monitor_page():
    """Spam monitor page"""
    return render_template('spam_monitor.html')

@app.route('/user/spam_monitor', methods=['GET', 'POST'])
@login_required
def user_spam_monitor():
    if request.method == 'POST':
        data = request.get_json()
        
        # Store old state to check if we need to change monitoring
        old_monitor_state = current_user.spam_monitor_active
        
        if 'telegram_username' in data:
            current_user.telegram_username = data['telegram_username'].strip().lstrip('@')
        
        if 'spam_monitor_active' in data:
            current_user.spam_monitor_active = data['spam_monitor_active']
        
        if 'spam_sender_names' in data:
            current_user.spam_sender_names = data['spam_sender_names']
        
        if 'selected_email_account' in data and data['selected_email_account']:
            current_user.selected_email_account = data['selected_email_account']
        
        db.session.commit()
        
        # Start or stop monitoring based on changes
        if old_monitor_state != current_user.spam_monitor_active:
            if current_user.spam_monitor_active:
                spam_monitor.start_monitoring()
            else:
                # Only stop if no other users have monitoring enabled
                active_count = User.query.filter_by(spam_monitor_active=True).count()
                if active_count == 0:
                    spam_monitor.stop_monitoring()
        
        return jsonify({'success': True, 'message': 'Settings updated'})
    
    # GET request - existing code
    return jsonify({
        'telegram_username': current_user.telegram_username,
        'spam_monitor_active': current_user.spam_monitor_active,
        'spam_sender_names': current_user.spam_sender_names,
        'selected_email_account': current_user.selected_email_account
    })

@app.route('/user/test_spam_monitor', methods=['POST'])
@login_required
def test_spam_monitor():
    """Test spam monitoring with current settings"""
    data = request.get_json()
    
    telegram_username = data.get('telegram_username', '').strip().lstrip('@')
    email_account_id = data.get('email_account_id')
    sender_names = data.get('sender_names', '')
    
    if not telegram_username:
        return jsonify({'success': False, 'error': 'Telegram username required'})
    
    if not email_account_id:
        return jsonify({'success': False, 'error': 'Email account required'})
    
    # Get the email account
    email_account = EmailAccount.query.filter_by(id=email_account_id, user_id=current_user.id).first()
    if not email_account:
        return jsonify({'success': False, 'error': 'Email account not found'})
    
    try:
        # Connect to email
        mail, error = get_cached_imap(
            email_account.email_address,
            email_account.password,
            email_account.imap_server,
            email_account.imap_port,
            email_account.use_ssl
        )
        
        if error:
            return jsonify({'success': False, 'error': f'Email connection failed: {error}'})
        
        # Find spam folder
        spam_folder = None
        for folder in ['Junk', 'Spam', 'Bulk Mail']:
            try:
                mail.select(folder)
                spam_folder = folder
                break
            except:
                continue
        
        if not spam_folder:
            return jsonify({'success': False, 'error': 'No spam folder found'})
        
        # Search for emails
        status, messages = mail.search(None, "ALL")
        if status != "OK":
            return jsonify({'success': False, 'error': 'Failed to search emails'})
        
        email_ids = messages[0].split()
        emails_checked = min(len(email_ids), 10)  # Check up to 10 emails
        
        # Send test call
        call_url = f"http://api.callmebot.com/start.php?user=@{telegram_username}&text=Spam+monitor+test+successful&lang=en-GB-Standard-B"
        response = requests.get(call_url, timeout=10)
        call_sent = response.status_code == 200
        
        return jsonify({
            'success': True,
            'emails_checked': emails_checked,
            'spam_folder': spam_folder,
            'call_sent': call_sent,
            'message': f'Checked {emails_checked} emails in {spam_folder} folder'
        })
        
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)})

def get_email_by_id(mail, email_id, folder="INBOX"):
    try:
        mail.select(folder)
        
        if isinstance(email_id, str):
            email_id_bytes = email_id.encode('utf-8')
        else:
            email_id_bytes = email_id
            
        status, msg_data = mail.fetch(email_id_bytes, '(RFC822)')
        
        if status != 'OK':
            return None, "Email not found"
            
        # Get the complete raw email
        raw_email = msg_data[0][1]
        
        # Parse the email for display
        msg = email.message_from_bytes(raw_email)
        
        # Get complete raw headers and body
        full_raw_email = raw_email.decode('utf-8', errors='replace')
        
        subject = "(No Subject)"
        if msg["Subject"]:
            subject_header = decode_header(msg["Subject"])
            if subject_header and subject_header[0][0]:
                if isinstance(subject_header[0][0], bytes):
                    subject = subject_header[0][0].decode('utf-8', errors='replace')
                else:
                    subject = str(subject_header[0][0])
        
        from_ = "Unknown Sender"
        if msg.get("From"):
            from_header = decode_header(msg.get("From"))
            if from_header and from_header[0][0]:
                if isinstance(from_header[0][0], bytes):
                    from_ = from_header[0][0].decode('utf-8', errors='replace')
                else:
                    from_ = str(from_header[0][0])
        
        to = ""
        if msg.get("To"):
            to_header = decode_header(msg.get("To"))
            if to_header and to_header[0][0]:
                if isinstance(to_header[0][0], bytes):
                    to = to_header[0][0].decode('utf-8', errors='replace')
                else:
                    to = str(to_header[0][0])
        
        date = msg.get("Date", "Unknown Date")
        body = ""
        html_body = ""
        
        # Extract body content for normal display
        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                content_disposition = str(part.get("Content-Disposition"))
                
                if "attachment" in content_disposition:
                    continue
                    
                if content_type == "text/plain":
                    payload = part.get_payload(decode=True)
                    if payload:
                        try:
                            body = payload.decode('utf-8', errors='replace')
                        except:
                            body = "[Unable to decode plain text content]"
                
                elif content_type == "text/html":
                    payload = part.get_payload(decode=True)
                    if payload:
                        try:
                            html_body = payload.decode('utf-8', errors='replace')
                        except:
                            html_body = "[Unable to decode HTML content]"
        else:
            content_type = msg.get_content_type()
            payload = msg.get_payload(decode=True)
            if payload:
                try:
                    if content_type == "text/plain":
                        body = payload.decode('utf-8', errors='replace')
                    elif content_type == "text/html":
                        html_body = payload.decode('utf-8', errors='replace')
                        body = "This email contains HTML content. View it in the detailed view."
                except:
                    body = "[Unable to decode email content]"
        
        if not body and html_body:
            body = "This email contains HTML content. View it in the detailed view."
        
        email_data = {
            'id': email_id if isinstance(email_id, str) else email_id.decode('utf-8'),
            'subject': subject,
            'from': from_,
            'to': to,
            'date': date,
            'body': body,
            'html_body': html_body,
            'content_type': 'html' if html_body else 'plain',
            'folder': folder,
            'raw_email': full_raw_email  # Add complete raw email
        }
        
        return email_data, None
        
    except Exception as e:
        return None, str(e)

@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        
        user = User.query.filter_by(username=username).first()
        
        if user and user.check_password(password) and user.is_active:
            login_user(user)
            next_page = request.args.get('next')
            return redirect(next_page or url_for('dashboard'))
        else:
            return render_template('login.html', error='Invalid username or password')
    
    return render_template('login.html')

@app.route('/dashboard')
@login_required
def dashboard():
    # Get user's own email accounts
    own_accounts = EmailAccount.query.filter_by(user_id=current_user.id, is_active=True).all()
    
    # Get shared email accounts
    shared_accounts = EmailAccountShare.query.filter_by(user_id=current_user.id).all()
    shared_account_ids = [share.email_account_id for share in shared_accounts]
    shared_email_accounts = EmailAccount.query.filter(
        EmailAccount.id.in_(shared_account_ids),
        EmailAccount.is_active == True
    ).all()
    
    # Combine both lists
    all_email_accounts = own_accounts + shared_email_accounts
    
    return render_template('dashboard.html', email_accounts=all_email_accounts)

@app.route('/admin')
@login_required
def admin_dashboard():
    if not current_user.is_admin:
        return redirect(url_for('dashboard'))
    
    # Show only active users by default
    users = User.query.filter_by(is_active=True).all()
    # Show only active email accounts by default
    email_accounts = EmailAccount.query.filter_by(is_active=True).all()
    return render_template('admin.html', users=users, email_accounts=email_accounts)

@app.route('/api/email_headers')
@login_required
def get_email_headers():
    email_id = request.args.get('email_id')
    account_id = request.args.get('account_id', type=int)
    folder = request.args.get('folder', 'INBOX')
    
    if not email_id or not account_id:
        return jsonify({'error': 'Email ID and Account ID required'}), 400
    
    # FIX: Check if user owns the account OR it's shared with them
    email_account = EmailAccount.query.filter_by(id=account_id, is_active=True).first()
    if not email_account:
        return jsonify({'error': 'Email account not found'}), 404
    
    # Check ownership OR sharing permissions
    is_owner = email_account.user_id == current_user.id
    is_shared = EmailAccountShare.query.filter_by(
        email_account_id=account_id, 
        user_id=current_user.id,
        can_read=True
    ).first()
    
    if not is_owner and not is_shared:
        return jsonify({'error': 'Access denied to this email account'}), 403
    
    try:
        mail, error = get_cached_imap(
            email_account.email_address,
            email_account.password,
            email_account.imap_server,
            email_account.imap_port,
            email_account.use_ssl
        )
        
        if error:
            return jsonify({'error': error}), 400
        
        # Fetch the complete raw email
        mail.select(folder)
        
        if isinstance(email_id, str):
            email_id_bytes = email_id.encode('utf-8')
        else:
            email_id_bytes = email_id
            
        status, msg_data = mail.fetch(email_id_bytes, '(RFC822)')
        
        if status != 'OK':
            return jsonify({'error': 'Email not found'}), 404
        
        raw_email = msg_data[0][1].decode('utf-8', errors='replace')
        
        return jsonify({
            'headers': raw_email,
            'subject': 'Raw Email'
        })
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/email_accounts/<int:account_id>', methods=['DELETE'])
@login_required
def admin_delete_email_account(account_id):
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    email_account = EmailAccount.query.get_or_404(account_id)
    
    # Instead of hard delete, mark as inactive
    email_account.is_active = False
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Email account deleted successfully'})

@app.route('/api/verify_email_account', methods=['POST'])
@login_required
def verify_email_account():
    """Verify email account credentials before adding"""
    data = request.get_json()
    
    email_address = data.get('email_address')
    password = data.get('password')
    imap_server = data.get('imap_server', 'imap.gmail.com')
    imap_port = data.get('imap_port', 993)
    use_ssl = data.get('use_ssl', True)
    
    # Basic email format validation
    import re
    email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    if not re.match(email_pattern, email_address):
        return jsonify({
            'success': False, 
            'error': 'Invalid email format'
        }), 400
    
    # Basic password validation
    if not password or len(password) < 1:
        return jsonify({
            'success': False,
            'error': 'Password is required'
        }), 400
    
    try:
        # Test IMAP connection
        mail, error = get_cached_imap(
            email_address, 
            password,
            imap_server,
            imap_port,
            use_ssl
        )
        
        if error:
            return jsonify({
                'success': False,
                'error': f'IMAP connection failed: {error}'
            }), 400
        
        # Test folder listing to verify full access
        folders, folder_error = get_email_folders(mail)
        
        if folder_error:
            return jsonify({
                'success': False,
                'error': f'Unable to access email folders: {folder_error}'
            }), 400
        
        return jsonify({
            'success': True,
            'message': 'Email account verified successfully',
            'folders_count': len(folders) if folders else 0
        })
        
    except Exception as e:
        return jsonify({
            'success': False,
            'error': f'Verification failed: {str(e)}'
        }), 400
    
@app.route('/admin/email_accounts/hard_delete/<int:account_id>', methods=['DELETE'])
@login_required
def admin_hard_delete_email_account(account_id):
    """Permanently delete an email account from the database"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    email_account = EmailAccount.query.get_or_404(account_id)
    
    # Hard delete from database
    db.session.delete(email_account)
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Email account permanently deleted'})

@app.route('/admin/email_accounts/inactive')
@login_required
def admin_get_inactive_email_accounts():
    """Get all inactive email accounts"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    inactive_accounts = EmailAccount.query.filter_by(is_active=False).all()
    
    return jsonify({
        'accounts': [{
            'id': acc.id,
            'email_address': acc.email_address,
            'imap_server': acc.imap_server,
            'imap_port': acc.imap_port,
            'user': {
                'username': acc.user.username,
                'email': acc.user.email
            },
            'created_at': acc.created_at.isoformat()
        } for acc in inactive_accounts]
    })

@app.route('/admin/users/inactive')
@login_required
def admin_get_inactive_users():
    """Get all inactive users (and optionally active users)"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    include_active = request.args.get('include_active', 'false').lower() == 'true'
    
    if include_active:
        users = User.query.all()  # Get all users
    else:
        users = User.query.filter_by(is_active=False).all()  # Only inactive
    
    return jsonify({
        'users': [{
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'is_admin': user.is_admin,
            'is_active': user.is_active,
            'email_accounts_count': len([acc for acc in user.email_accounts if acc.is_active]),
            'created_at': user.created_at.isoformat()
        } for user in users]
    })

@app.route('/admin/users/hard_delete/<int:user_id>', methods=['DELETE'])
@login_required
def admin_hard_delete_user(user_id):
    """Permanently delete a user from the database"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    user = User.query.get_or_404(user_id)
    
    # Prevent self-deletion
    if user.id == current_user.id:
        return jsonify({'error': 'Cannot delete your own account'}), 400
    
    # First, delete all associated email accounts
    EmailAccount.query.filter_by(user_id=user_id).delete()
    
    # Then delete the user
    db.session.delete(user)
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'User permanently deleted'})

@app.route('/admin/users/<int:user_id>/reactivate', methods=['POST'])
@login_required
def admin_reactivate_user(user_id):
    """Reactivate an inactive user"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    user = User.query.get_or_404(user_id)
    user.is_active = True
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'User reactivated'})

@app.route('/admin/email_accounts/<int:account_id>/reactivate', methods=['POST'])
@login_required
def admin_reactivate_email_account(account_id):
    """Reactivate an inactive email account"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    email_account = EmailAccount.query.get_or_404(account_id)
    email_account.is_active = True
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Email account reactivated'})

@app.route('/api/email_accounts', methods=['GET', 'POST'])
@login_required
def manage_email_accounts():
    if request.method == 'GET':
        accounts = EmailAccount.query.filter_by(user_id=current_user.id, is_active=True).all()
        return jsonify({
            'accounts': [{
                'id': acc.id,
                'email_address': acc.email_address,
                'imap_server': acc.imap_server,
                'is_active': acc.is_active
            } for acc in accounts]
        })
    
    elif request.method == 'POST':
        data = request.get_json()
        
        # ENHANCED duplicate validation
        email_address = data['email_address'].lower().strip()  # Normalize email
        
        # Check in user's own accounts
        existing_account = EmailAccount.query.filter_by(
            user_id=current_user.id, 
            email_address=email_address,
            is_active=True
        ).first()
        
        if existing_account:
            return jsonify({'error': 'Email account already exists'}), 400
        
        # NEW: Check in shared accounts too
        shared_duplicate = EmailAccountShare.query.join(EmailAccount).filter(
            EmailAccountShare.user_id == current_user.id,
            EmailAccount.email_address == email_address,
            EmailAccount.is_active == True
        ).first()
        
        if shared_duplicate:
            return jsonify({'error': 'This email account is already shared with you'}), 400
        
        current_count = EmailAccount.query.filter_by(user_id=current_user.id, is_active=True).count()
        if current_count >= 5:
            return jsonify({'error': 'Account limit reached'}), 400
        
        email_account = EmailAccount(
            user_id=current_user.id,
            email_address=email_address,  # Use normalized email
            imap_server=data.get('imap_server', 'imap.gmail.com'),
            imap_port=data.get('imap_port', 993),
            use_ssl=data.get('use_ssl', True)
        )
        email_account.password = data['password']
        
        db.session.add(email_account)
        db.session.commit()
        
        return jsonify({'success': True, 'message': 'Email account added successfully'})

@app.route('/api/email_accounts/<int:account_id>', methods=['DELETE'])
@login_required
def delete_email_account(account_id):
    account = EmailAccount.query.filter_by(id=account_id, user_id=current_user.id).first()
    
    if not account:
        return jsonify({'error': 'Account not found'}), 404
    
    account.is_active = False
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Email account deleted successfully'})

@app.route('/api/emails')
@login_required
def get_emails():
    account_id = request.args.get('account_id', type=int)
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    folder = request.args.get('folder', 'INBOX', type=str)
    search_term = request.args.get('search', '', type=str)
    
    if not account_id:
        return jsonify({'error': 'Account ID required'}), 400
    
    # Check if user owns the account or it's shared with them
    email_account = EmailAccount.query.filter_by(id=account_id, is_active=True).first()
    if not email_account:
        return jsonify({'error': 'Email account not found'}), 404
    
    # Check ownership or sharing permissions
    is_owner = email_account.user_id == current_user.id
    is_shared = EmailAccountShare.query.filter_by(
        email_account_id=account_id, 
        user_id=current_user.id,
        can_read=True
    ).first()
    
    if not is_owner and not is_shared:
        return jsonify({'error': 'Access denied to this email account'}), 403
    
    try:
        mail, error = get_cached_imap(
            email_account.email_address, 
            email_account.password,
            email_account.imap_server,
            email_account.imap_port,
            email_account.use_ssl
        )
        
        if error:
            return jsonify({'error': error}), 400
        
        # Use search if search_term provided, otherwise get all
        if search_term:
            emails, total_pages, total_emails, error = fetch_emails_with_search(mail, folder, search_term, page, per_page)
        else:
            emails, total_pages, total_emails, error = fetch_emails(mail, folder, page, per_page)
        
        if error:
            return jsonify({'error': error}), 400
        
        return jsonify({
            'emails': emails,
            'pagination': {
                'page': page,
                'per_page': per_page,
                'total_pages': total_pages,
                'total_emails': total_emails,
                'has_prev': page > 1,
                'has_next': page < total_pages
            },
            'current_folder': folder,
            'account_email': email_account.email_address,
            'search_term': search_term,
            'is_shared': not is_owner  # Add this to indicate if it's a shared account
        })
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500

def fetch_emails_with_search(mail, folder="INBOX", search_term="", page=1, per_page=20):
    try:
        mail.select(folder)
        
        # IMAP search criteria - search in subject, from, and body
        search_criteria = f'(OR OR (SUBJECT "{search_term}") (FROM "{search_term}") (BODY "{search_term}"))'
        
        status, messages = mail.search(None, search_criteria)
        
        if status != 'OK':
            return [], 0, 0, "Search failed"
            
        email_ids = messages[0].split()
        
        if not email_ids:
            return [], 0, 0, None
        
        email_ids = [int(id) for id in email_ids]
        email_ids.sort(reverse=True)  # Show newest first
        
        total_emails = len(email_ids)
        total_pages = (total_emails + per_page - 1) // per_page
        
        start_idx = (page - 1) * per_page
        end_idx = start_idx + per_page
        start_idx = max(0, min(start_idx, total_emails))
        end_idx = max(0, min(end_idx, total_emails))
        
        page_email_ids = email_ids[start_idx:end_idx]
        if not page_email_ids:
            return [], 0, 0, None
        
        # Fetch only list fields; the full body is fetched when the message is opened.
        id_set = ','.join(str(eid) for eid in page_email_ids)
        status, msg_data = mail.fetch(
            id_set,
            '(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])'
        )
        
        if status != 'OK':
            return [], 0, 0, 'Failed to fetch emails'
        
        emails = []
        fetch_items = parse_fetch_response(msg_data)
        
        for msg_id_bytes, raw_email_bytes in fetch_items:
            email_id = msg_id_bytes.decode() if isinstance(msg_id_bytes, bytes) else str(msg_id_bytes)
            msg = email.message_from_bytes(raw_email_bytes)
            
            subject = "(No Subject)"
            if msg["Subject"]:
                try:
                    subject_header = decode_header(msg["Subject"])
                    subject_parts = []
                    for part, encoding in subject_header:
                        if isinstance(part, bytes):
                            if encoding:
                                subject_parts.append(part.decode(encoding))
                            else:
                                subject_parts.append(part.decode('utf-8', errors='replace'))
                        else:
                            subject_parts.append(part)
                    subject = ''.join(subject_parts)
                except Exception:
                    subject = "(Unable to decode subject)"
            
            from_ = "Unknown Sender"
            if msg.get("From"):
                try:
                    from_header = decode_header(msg.get("From"))
                    from_parts = []
                    for part, encoding in from_header:
                        if isinstance(part, bytes):
                            if encoding:
                                from_parts.append(part.decode(encoding))
                            else:
                                from_parts.append(part.decode('utf-8', errors='replace'))
                        else:
                            from_parts.append(part)
                    from_ = ''.join(from_parts)
                except Exception:
                    from_ = "(Unable to decode sender)"
            
            date = msg.get("Date", "Unknown Date")
            
            emails.append({
                'id': str(email_id),
                'subject': subject,
                'from': from_,
                'date': date,
                'body_preview': 'Open to read message',
                'folder': folder
            })
        
        return emails, total_pages, total_emails, None
        
    except Exception as e:
        return None, 0, 0, str(e)

@app.route('/message/<email_id>')
@login_required
def view_message(email_id):
    account_id = request.args.get('account_id', type=int)
    folder = request.args.get('folder', 'INBOX')
    
    if not account_id:
        return render_template('message.html', error='Account ID required')
    
    # Check if user owns the account OR it's shared with them
    email_account = EmailAccount.query.filter_by(id=account_id, is_active=True).first()
    if not email_account:
        return render_template('message.html', error='Email account not found')
    
    # Check ownership or sharing permissions
    is_owner = email_account.user_id == current_user.id
    is_shared = EmailAccountShare.query.filter_by(
        email_account_id=account_id, 
        user_id=current_user.id,
        can_read=True
    ).first()
    
    if not is_owner and not is_shared:
        return render_template('message.html', error='Access denied to this email account')
    
    try:
        mail, error = get_cached_imap(
            email_account.email_address,
            email_account.password,
            email_account.imap_server,
            email_account.imap_port,
            email_account.use_ssl
        )
        
        if error:
            return render_template('message.html', error=error)
        
        email_data, error = get_email_by_id(mail, email_id, folder)
        
        if error:
            return render_template('message.html', error=error)
        
        # Pass sharing information to template
        return render_template('message.html', 
                             email=email_data, 
                             current_folder=folder, 
                             account_id=account_id,
                             is_shared_account=not is_owner)  # Add this flag
        
    except Exception as e:
        return render_template('message.html', error=str(e))
    
@app.route('/api/check_delete_permission')
@login_required
def check_delete_permission():
    """Check if user has delete permission for a shared account"""
    account_id = request.args.get('account_id', type=int)
    
    if not account_id:
        return jsonify({'error': 'Account ID required'}), 400
    
    email_account = EmailAccount.query.filter_by(id=account_id, is_active=True).first()
    if not email_account:
        return jsonify({'error': 'Email account not found'}), 404
    
    is_owner = email_account.user_id == current_user.id
    share_permission = EmailAccountShare.query.filter_by(
        email_account_id=account_id, 
        user_id=current_user.id
    ).first()
    
    can_delete = is_owner or (share_permission and share_permission.can_delete)
    
    return jsonify({
        'can_delete': can_delete,
        'is_owner': is_owner
    })

@app.route('/api/folders')
@login_required
def get_folders():
    account_id = request.args.get('account_id', type=int)
    
    if not account_id:
        return jsonify({'error': 'Account ID required'}), 400
    
    # Check if user owns the account or it's shared with them
    email_account = EmailAccount.query.filter_by(id=account_id, is_active=True).first()
    if not email_account:
        return jsonify({'error': 'Email account not found'}), 404
    
    # Check ownership or sharing permissions
    is_owner = email_account.user_id == current_user.id
    is_shared = EmailAccountShare.query.filter_by(
        email_account_id=account_id, 
        user_id=current_user.id,
        can_read=True
    ).first()
    
    if not is_owner and not is_shared:
        return jsonify({'error': 'Access denied to this email account'}), 403
    
    try:
        mail, error = get_cached_imap(
            email_account.email_address,
            email_account.password,
            email_account.imap_server,
            email_account.imap_port,
            email_account.use_ssl
        )
        
        if error:
            return jsonify({'error': error}), 400
        
        folders, error = get_email_folders(mail)
        
        if error:
            return jsonify({'error': error}), 400
        
        return jsonify({'folders': folders})
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/delete_email', methods=['POST'])
@login_required
def delete_email():
    data = request.get_json()
    email_id = data.get('email_id')
    folder = data.get('folder', 'INBOX')
    account_id = data.get('account_id')
    
    if not email_id or not account_id:
        return jsonify({'error': 'Email ID and Account ID required'}), 400
    
    # Check permissions
    email_account = EmailAccount.query.filter_by(id=account_id, is_active=True).first()
    if not email_account:
        return jsonify({'error': 'Email account not found'}), 404
    
    is_owner = email_account.user_id == current_user.id
    share_permission = EmailAccountShare.query.filter_by(
        email_account_id=account_id, 
        user_id=current_user.id
    ).first()
    
    can_delete = is_owner or (share_permission and share_permission.can_delete)
    
    if not can_delete:
        return jsonify({'error': 'Delete permission denied for this account'}), 403
    
    # Rest of the delete logic remains the same...
    try:
        mail, error = get_cached_imap(
            email_account.email_address,
            email_account.password,
            email_account.imap_server,
            email_account.imap_port,
            email_account.use_ssl
        )
        
        if error:
            return jsonify({'error': error}), 400
        
        mail.select(folder)
        
        if isinstance(email_id, str):
            email_id_bytes = email_id.encode('utf-8')
        else:
            email_id_bytes = email_id
        
        status, response = mail.store(email_id_bytes, '+FLAGS', '\\Deleted')
        
        if status != 'OK':
            return jsonify({'error': 'Failed to mark email for deletion'}), 400
        
        status, response = mail.expunge()
        
        if status != 'OK':
            return jsonify({'error': 'Failed to permanently delete email'}), 400
        
        return jsonify({'success': True, 'message': 'Email deleted successfully'})
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/admin/create_user', methods=['POST'])
@login_required
def admin_create_user():
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized - Admin access required'}), 403
    
    data = request.get_json()
    
    if not all(k in data for k in ['username', 'email', 'password']):
        return jsonify({'error': 'Missing required fields'}), 400
    
    if User.query.filter_by(username=data['username']).first():
        return jsonify({'error': 'Username already exists'}), 400
    
    if User.query.filter_by(email=data['email']).first():
        return jsonify({'error': 'Email already registered'}), 400
    
    user = User(
        username=data['username'],
        email=data['email'],
        is_admin=data.get('is_admin', False)
    )
    user.set_password(data['password'])
    
    db.session.add(user)
    db.session.commit()
    
    return jsonify({
        'success': True, 
        'message': 'User created successfully'
    })

@app.route('/admin/users/shareable')
@login_required
def get_shareable_users():
    """Get all users that can receive shared email accounts (Admin only)"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    # Get all active non-admin users (excluding the current admin)
    users = User.query.filter(
        User.is_active == True,
        User.id != current_user.id  # Exclude current admin
    ).all()
    
    return jsonify({
        'users': [{
            'id': user.id,
            'username': user.username,
            'email': user.email,
            'is_admin': user.is_admin,
            'email_accounts_count': len([acc for acc in user.email_accounts if acc.is_active]),
            'created_at': user.created_at.isoformat()
        } for user in users]
    })

@app.route('/admin/users/<int:user_id>', methods=['PUT', 'DELETE'])
@login_required
def admin_manage_user(user_id):
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    user = User.query.get_or_404(user_id)
    
    if request.method == 'PUT':
        data = request.get_json()
        
        if user.id == current_user.id and data.get('is_admin') is False:
            return jsonify({'error': 'Cannot remove your own admin privileges'}), 400
        
        if 'username' in data and data['username'] != user.username:
            if User.query.filter_by(username=data['username']).first():
                return jsonify({'error': 'Username already exists'}), 400
            user.username = data['username']
        
        if 'email' in data and data['email'] != user.email:
            if User.query.filter_by(email=data['email']).first():
                return jsonify({'error': 'Email already registered'}), 400
            user.email = data['email']
        
        if 'is_admin' in data:
            user.is_admin = data['is_admin']
        
        if 'is_active' in data:
            user.is_active = data['is_active']
        
        if 'password' in data and data['password']:
            user.set_password(data['password'])
        
        db.session.commit()
        return jsonify({'success': True, 'message': 'User updated successfully'})
    
    elif request.method == 'DELETE':
        if user.id == current_user.id:
            return jsonify({'error': 'Cannot delete your own account'}), 400
        
        user.is_active = False
        db.session.commit()
        return jsonify({'success': True, 'message': 'User deactivated successfully'})
    
def migrate_database():
    """Add new columns to user table"""
    db_path = 'instance/email_client.db'  # Adjust if your DB is elsewhere
    
    if not os.path.exists(db_path):
        print("Database doesn't exist, creating new one...")
        db.create_all()
        return
    
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # Check which columns exist
        cursor.execute("PRAGMA table_info(user)")
        columns = [column[1] for column in cursor.fetchall()]
        
        # Add missing columns
        if 'spam_monitor_active' not in columns:
            print("Adding spam_monitor_active column...")
            cursor.execute("ALTER TABLE user ADD COLUMN spam_monitor_active BOOLEAN DEFAULT 0")
        
        if 'spam_sender_names' not in columns:
            print("Adding spam_sender_names column...")
            cursor.execute("ALTER TABLE user ADD COLUMN spam_sender_names TEXT DEFAULT ''")
        
        if 'telegram_username' not in columns:
            print("Adding telegram_username column...")
            cursor.execute("ALTER TABLE user ADD COLUMN telegram_username VARCHAR(120)")
        
        if 'selected_email_account' not in columns:
            print("Adding selected_email_account column...")
            cursor.execute("ALTER TABLE user ADD COLUMN selected_email_account INTEGER")
        
        conn.commit()
        conn.close()
        print("Database migration completed!")
        
    except Exception as e:
        print(f"Migration error: {e}")

@app.route('/admin/email_accounts', methods=['POST'])
@login_required
def admin_create_email_account():
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    data = request.get_json()
    
    # Add duplicate validation for admin - FIXED
    existing_account = EmailAccount.query.filter_by(
        user_id=data['user_id'],
        email_address=data['email_address'],
        is_active=True
    ).first()
    
    if existing_account:
        return jsonify({'error': 'Email account already exists for this user'}), 400
    
    email_account = EmailAccount(
        user_id=data['user_id'],
        email_address=data['email_address'],
        imap_server=data.get('imap_server', 'imap.gmail.com'),
        imap_port=data.get('imap_port', 993),
        use_ssl=data.get('use_ssl', True)
    )
    email_account.password = data['password']
    
    db.session.add(email_account)
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Email account created successfully'})

@app.route('/admin/email_accounts/<int:account_id>/password')
@login_required
def get_email_account_password(account_id):
    """Get email account password (Admin only) - with security confirmation"""
    if not current_user.is_admin:
        return jsonify({'error': 'Unauthorized - Admin access required'}), 403
    
    email_account = EmailAccount.query.get_or_404(account_id)
    
    # Return the decrypted password
    return jsonify({
        'success': True,
        'password': email_account.password,  # This returns the decrypted password
        'email': email_account.email_address
    })

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

if __name__ == '__main__':
    with app.app_context():
        # Uncomment the next line to reset database (will lose all data)
        #db.drop_all()
        
        db.create_all()
        
        if not User.query.filter_by(username='admin').first():
            admin = User(username='admin', email='admin@example.com', is_admin=True)
            admin.set_password('admin123')
            db.session.add(admin)
            db.session.commit()
            print("Admin user created: username='admin', password='admin123'")

            # Start background monitoring
            start_background_monitoring()
    
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 8080)), threaded=True)