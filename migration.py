# migration.py
from app import app, db
from models import User, EmailAccount, EmailAccountShare
from sqlalchemy import text

def migrate_database():
    with app.app_context():
        # Get database connection
        conn = db.engine.connect()
        
        try:
            # Check if telegram_username column exists
            result = conn.execute(text("PRAGMA table_info(user)"))
            columns = [row[1] for row in result]
            
            if 'telegram_username' not in columns:
                print("Adding telegram_username column to user table...")
                conn.execute(text("ALTER TABLE user ADD COLUMN telegram_username VARCHAR(120)"))
                print("Migration completed successfully!")
            else:
                print("telegram_username column already exists.")
            
            # Add missing columns for spam monitor
            if 'spam_monitor_active' not in columns:
                print("Adding spam_monitor_active column to user table...")
                conn.execute(text("ALTER TABLE user ADD COLUMN spam_monitor_active BOOLEAN DEFAULT 0"))
            
            if 'spam_sender_names' not in columns:
                print("Adding spam_sender_names column to user table...")
                conn.execute(text("ALTER TABLE user ADD COLUMN spam_sender_names TEXT DEFAULT ''"))
            
            if 'selected_email_account' not in columns:
                print("Adding selected_email_account column to user table...")
                conn.execute(text("ALTER TABLE user ADD COLUMN selected_email_account INTEGER"))
            
            # Create indexes for performance
            print("Creating database indexes for performance...")
            
            # Indexes on user table
            try:
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_is_active ON user(is_active)"))
                print("  Created index: idx_user_is_active")
            except Exception as e:
                print(f"  Index idx_user_is_active: {e}")
            
            try:
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_spam_monitor_active ON user(spam_monitor_active)"))
                print("  Created index: idx_user_spam_monitor_active")
            except Exception as e:
                print(f"  Index idx_user_spam_monitor_active: {e}")
            
            try:
                conn.execute(text("CREATE INDEX IF NOT EXISTS idx_user_selected_email_account ON user(selected_email_account)"))
                print("  Created index: idx_user_selected_email_account")
            except Exception as e:
                print(f"  Index idx_user_selected_email_account: {e}")
            
            # Indexes on email_account table
            try:
                result = conn.execute(text("PRAGMA table_info(email_account)"))
                ea_columns = [row[1] for row in result]
                if 'user_id' in ea_columns:
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_email_account_user_id ON email_account(user_id)"))
                    print("  Created index: idx_email_account_user_id")
                if 'is_active' in ea_columns:
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_email_account_is_active ON email_account(is_active)"))
                    print("  Created index: idx_email_account_is_active")
            except Exception as e:
                print(f"  Email account indexes: {e}")
            
            # Indexes on email_account_share table
            try:
                result = conn.execute(text("PRAGMA table_info(email_account_share)"))
                eas_columns = [row[1] for row in result]
                if 'email_account_id' in eas_columns:
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_email_account_share_account_id ON email_account_share(email_account_id)"))
                    print("  Created index: idx_email_account_share_account_id")
                if 'user_id' in eas_columns:
                    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_email_account_share_user_id ON email_account_share(user_id)"))
                    print("  Created index: idx_email_account_share_user_id")
            except Exception as e:
                print(f"  Email account share indexes: {e}")
            
            print("Index creation completed!")
            conn.commit()
        except Exception as e:
            print(f"Migration error: {e}")
        finally:
            conn.close()

if __name__ == "__main__":
    migrate_database()