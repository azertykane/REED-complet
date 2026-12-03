import os
from datetime import timedelta

class Config:
    # Security
    SECRET_KEY = os.environ.get('SECRET_KEY')
    
    # PostgreSQL Supabase (use the Supabase pooler URL in production)
    DATABASE_URL = os.environ.get('DATABASE_URL')
    
    if DATABASE_URL:
        # Convert postgres:// to postgresql:// for SQLAlchemy
        if DATABASE_URL.startswith('postgres://'):
            DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)

        # Render/Supabase may provide a SQLAlchemy psycopg v3 URL. The project
        # ships psycopg2-binary, so use its matching dialect instead of failing
        # at application boot when the optional psycopg v3 package is absent.
        if DATABASE_URL.startswith('postgresql+psycopg://'):
            DATABASE_URL = DATABASE_URL.replace(
                'postgresql+psycopg://', 'postgresql+psycopg2://', 1
            )
        
        SQLALCHEMY_DATABASE_URI = DATABASE_URL
    else:
        # Fallback SQLite pour développement local
        basedir = os.path.abspath(os.path.dirname(__file__))
        SQLALCHEMY_DATABASE_URI = 'sqlite:///' + os.path.join(basedir, 'instance', 'amicale.db')
    
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_recycle': 300,
        'pool_pre_ping': True,
    }
    
    # Supabase Storage: this server-only key must never be exposed to browsers.
    SUPABASE_URL = os.environ.get('SUPABASE_URL', '').rstrip('/')
    SUPABASE_SERVICE_ROLE_KEY = os.environ.get('SUPABASE_SERVICE_ROLE_KEY', '')
    SUPABASE_STORAGE_BUCKET = os.environ.get('SUPABASE_STORAGE_BUCKET', 'Reed-Doc')
    USE_SUPABASE_STORAGE = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)

    # Public canonical URL used by search engines and the XML sitemap.
    SITE_URL = os.environ.get('SITE_URL', 'https://reed-diamniadio.com').rstrip('/')

    # Local fallback is for development only.
    UPLOAD_FOLDER = os.path.join(os.getcwd(), 'static/uploads')  # Chemin absolu
    ALLOWED_EXTENSIONS = {'pdf', 'png', 'jpg', 'jpeg', 'mp4', 'mov', 'webm'}
    MAX_CONTENT_LENGTH = 50 * 1024 * 1024  # REED-doc bucket limit: 50 MB
    
    # SendGrid configuration
    SENDGRID_API_KEY = os.environ.get('SENDGRID_API_KEY', '')
    MAIL_DEFAULT_SENDER = os.environ.get('MAIL_DEFAULT_SENDER', '')
    
    # Admin credentials
    ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', '')
    ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', '')
    
    # Session
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=20)
    SESSION_COOKIE_NAME = 'reed_session'
    
    # Production settings
    FORCE_HTTPS = os.environ.get('FORCE_HTTPS', 'false').lower() == 'true'
    SESSION_COOKIE_SECURE = FORCE_HTTPS
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Strict'
    WTF_CSRF_TIME_LIMIT = 3600
    WTF_CSRF_SSL_STRICT = True
