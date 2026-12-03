import os
import time
import threading
import hmac
from collections import defaultdict
from flask import Flask, Response, render_template, request, redirect, url_for, flash, send_file, jsonify, session, send_from_directory
from flask_wtf.csrf import CSRFProtect, CSRFError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename
from datetime import datetime
import io
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib.colors import HexColor
import requests
import json

from config import Config
from database import db, StudentRequest, ApplicationStatus
from reed_assistant import answer_question

app = Flask(__name__)
app.config.from_object(Config)
if not app.config['SECRET_KEY']:
    raise RuntimeError('SECRET_KEY doit etre configure avant le demarrage de l application.')
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
csrf = CSRFProtect(app)
_login_attempts = defaultdict(list)
_login_attempts_lock = threading.Lock()
_assistant_attempts = defaultdict(list)
_assistant_attempts_lock = threading.Lock()

UPLOAD_MIME_TYPES = {
    'pdf': 'application/pdf',
    'png': 'image/png',
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'mp4': 'video/mp4',
    'mov': 'video/quicktime',
    'webm': 'video/webm',
}

@app.before_request
def enforce_https():
    if app.config['FORCE_HTTPS'] and not request.is_secure:
        return redirect(request.url.replace('http://', 'https://', 1), code=308)

@app.after_request
def set_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=()'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
        "font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com; "
        "img-src 'self' data: https:; connect-src 'self'"
    )
    if request.is_secure:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    return response

# Initialize database
db.init_app(app)
def ensure_database_columns():
    """Vérifie et ajoute les colonnes manquantes au démarrage"""
    try:
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        
        if 'student_request' in inspector.get_table_names():
            columns = [col['name'] for col in inspector.get_columns('student_request')]
            is_postgres = db.engine.dialect.name == 'postgresql'
            
            with db.engine.connect() as conn:
                def add_column(name, definition):
                    if name in columns:
                        return
                    clause = ' IF NOT EXISTS' if is_postgres else ''
                    conn.execute(text(
                        f'ALTER TABLE student_request ADD COLUMN{clause} {name} {definition}'
                    ))
                    print(f"✓ Colonne {name} ajoutée")

                add_column('region_universitaire', "VARCHAR(100) DEFAULT 'Dakar'")
                add_column('categorie', "VARCHAR(20) DEFAULT 'etudiant'")
                add_column('etablissement', "VARCHAR(200) DEFAULT ''")
                add_column('bulletin_s2', 'VARCHAR(300)')
                add_column('request_type', "VARCHAR(20) DEFAULT 'logement'")
                add_column('nouveau_bachelier', 'BOOLEAN')
                add_column('niveau_etude', 'VARCHAR(10)')
                add_column('appartement', 'VARCHAR(100)')
                add_column('chambre', 'VARCHAR(100)')
                add_column('admission_published', 'BOOLEAN DEFAULT FALSE')
                
                conn.commit()
    except Exception as e:
        print(f"Note: {e}")

# Appeler la fonction
with app.app_context():
    db.create_all()
    ensure_database_columns()
# Create necessary directories
upload_folder = app.config['UPLOAD_FOLDER']
os.makedirs('static/uploads', exist_ok=True)
os.makedirs('instance', exist_ok=True)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']

def allowed_upload(file):
    """Validate extension and file signature before storing an attachment."""
    if not file or not file.filename or not allowed_file(file.filename):
        return False

    extension = file.filename.rsplit('.', 1)[1].lower()
    try:
        file.stream.seek(0)
        header = file.stream.read(32)
        file.stream.seek(0)
        if extension == 'pdf':
            return header.startswith(b'%PDF-')
        if extension == 'png':
            return header.startswith(b'\x89PNG\r\n\x1a\n')
        if extension in {'jpg', 'jpeg'}:
            return header.startswith(b'\xff\xd8\xff')
        if extension in {'mp4', 'mov'}:
            return len(header) >= 12 and header[4:8] == b'ftyp'
        if extension == 'webm':
            return header.startswith(b'\x1a\x45\xdf\xa3')
    finally:
        file.stream.seek(0)
    return False

def allowed_pdf_upload(file):
    """Accept only a genuine PDF for housing application documents."""
    if not file or not file.filename or not file.filename.lower().endswith('.pdf'):
        return False
    try:
        file.stream.seek(0)
        is_pdf = file.stream.read(8).startswith(b'%PDF-')
        file.stream.seek(0)
        return is_pdf
    except (AttributeError, OSError):
        return False

def client_ip():
    return request.remote_addr or 'unknown'

def login_is_rate_limited(ip_address):
    now = time.time()
    with _login_attempts_lock:
        attempts = [value for value in _login_attempts[ip_address] if now - value < 900]
        _login_attempts[ip_address] = attempts
        return len(attempts) >= 5

def record_failed_login(ip_address):
    with _login_attempts_lock:
        _login_attempts[ip_address].append(time.time())

def clear_failed_logins(ip_address):
    with _login_attempts_lock:
        _login_attempts.pop(ip_address, None)

def assistant_is_rate_limited(ip_address):
    now = time.time()
    with _assistant_attempts_lock:
        attempts = [value for value in _assistant_attempts[ip_address] if now - value < 60]
        _assistant_attempts[ip_address] = attempts
        if len(attempts) >= 15:
            return True
        attempts.append(now)
        return False

def get_storage_bucket():
    """Return the configured private Supabase bucket for attachments."""
    if not app.config['USE_SUPABASE_STORAGE']:
        return None

    try:
        from supabase import create_client
        client = create_client(
            app.config['SUPABASE_URL'],
            app.config['SUPABASE_SERVICE_ROLE_KEY']
        )
        return client.storage.from_(app.config['SUPABASE_STORAGE_BUCKET'])
    except ImportError as error:
        raise RuntimeError('The Python supabase package is required for remote storage.') from error

def save_uploaded_file(file, filename):
    """Store an attachment in REED-doc, or locally during development."""
    bucket = get_storage_bucket()
    if bucket:
        object_path = f'requests/{filename}'
        # storage3 expects file bytes (or a filesystem path), not Flask's
        # temporary SpooledTemporaryFile stream.
        content = file.read()
        if not content:
            raise ValueError('Le fichier envoyé est vide.')
        bucket.upload(
            path=object_path,
            file=content,
            file_options={
                'content-type': UPLOAD_MIME_TYPES[filename.rsplit('.', 1)[1].lower()],
                'upsert': 'false'
            }
        )
        return object_path

    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)
    return filename

def delete_uploaded_files(filenames):
    """Delete attachments from REED-doc, or from the local development fallback."""
    valid_filenames = [filename for filename in filenames if filename]
    if not valid_filenames:
        return

    bucket = get_storage_bucket()
    if bucket:
        bucket.remove(valid_filenames)
        return

    for filename in valid_filenames:
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        if os.path.exists(filepath):
            os.remove(filepath)

def init_database():
    """Initialiser la base de données"""
    with app.app_context():
        try:
            db.create_all()
            print("✓ Base de données initialisée")
        except Exception as e:
            print(f"✗ Erreur création base de données: {str(e)}")
            try:
                db.create_all()
                print("✓ Base de données recréée")
            except Exception as e2:
                print(f"✗ Erreur grave: {str(e2)}")

# Fonction SendGrid améliorée avec timeout
def send_email_sendgrid(to_email, subject, body, from_email=None):
    """Envoyer un email via SendGrid API v3"""
    try:
        api_key = app.config['SENDGRID_API_KEY']
        if not api_key:
            print("✗ SendGrid API Key non configurée")
            return False
        
        if from_email is None:
            from_email = app.config['MAIL_DEFAULT_SENDER']
            if not from_email:
                print("✗ Expéditeur non configuré")
                return False
        
        url = "https://api.sendgrid.com/v3/mail/send"
        
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        
        data = {
            "personalizations": [
                {
                    "to": [{"email": to_email}],
                    "subject": subject
                }
            ],
            "from": {"email": from_email},
            "content": [
                {
                    "type": "text/plain",
                    "value": body
                }
            ]
        }
        
        response = requests.post(url, headers=headers, json=data, timeout=30)
        
        if response.status_code in [200, 202]:
            print(f"✓ Email envoyé à {to_email}")
            return True
        else:
            print(f"✗ Erreur SendGrid ({response.status_code}): {response.text[:200]}")
            return False
            
    except requests.exceptions.Timeout:
        print(f"✗ Timeout SendGrid pour {to_email}")
        return False
    except Exception as e:
        print(f"✗ Exception SendGrid pour {to_email}: {str(e)}")
        return False

def send_email_async(to_email, subject, body):
    """Envoyer un email en arrière-plan"""
    try:
        send_email_sendgrid(to_email, subject, body)
    except Exception as e:
        print(f"Erreur dans send_email_async: {str(e)}")

# Routes
@app.route('/robots.txt')
def robots_txt():
    """Tell search engines which public pages they may crawl."""
    return Response(
        'User-agent: *\n'
        'Allow: /\n'
        'Disallow: /admin/\n'
        'Disallow: /uploads/\n'
        f'Sitemap: {app.config["SITE_URL"]}/sitemap.xml\n',
        mimetype='text/plain'
    )

@app.route('/sitemap.xml')
def sitemap_xml():
    """Expose the public REED pages for Search Console and search engines."""
    public_routes = ('index', 'information', 'histoire_reed', 'formulaire', 'bourse_info_page', 'admis')
    base_url = app.config['SITE_URL']
    urls = [f'{base_url}{url_for(endpoint)}' for endpoint in public_routes]
    entries = ''.join(f'  <url><loc>{url}</loc></url>\n' for url in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{entries}</urlset>'
    return Response(xml, mimetype='application/xml')

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/information')
def information():
    return render_template('information.html')

@app.route('/histoire-reed')
def histoire_reed():
    presidents = [
        {'image': 'images/presidents/1.jpeg', 'name': 'Arona Ngom', 'term': 'Magistère 1 & 4', 'number': '01', 'initials': 'AN'},
        {'image': 'images/presidents/2.jpeg', 'name': 'Moustapha Sambou (Elhadji)', 'term': 'Magistère 2', 'number': '02', 'initials': 'MS'},
        {'image': 'images/presidents/3.jpeg', 'name': 'Alassane Diaw', 'term': 'Magistère 3', 'number': '03', 'initials': 'AD'},
        {'image': 'images/presidents/5.jpeg', 'name': 'Adama Mohamed Mbaye', 'term': 'Magistère 5', 'number': '05', 'initials': 'AM'},
        {'image': 'images/presidents/6.jpeg', 'name': 'Mamadou Gueye', 'term': 'Magistère 6', 'number': '06', 'initials': 'MG'},
        {'image': 'images/presidents/7.jpeg', 'name': 'Ousmane Sow', 'term': 'Magistère 7', 'number': '07', 'initials': 'OS'},
        {'image': 'images/presidents/8.jpeg', 'name': 'Mamadou Lamarana Diallo', 'term': 'Magistère 8', 'number': '08', 'initials': 'MD'},
        {'image': 'images/presidents/9.jpeg', 'name': 'Moussa Dabo', 'term': 'Magistère 9', 'number': '09', 'initials': 'MD'},
        {'image': 'images/presidents/10.jpeg', 'name': 'Thione Ngom', 'term': 'Magistère 10', 'number': '10', 'initials': 'TN'},
        {'image': 'images/presidents/11.jpeg', 'name': 'Ibrahima Sene', 'term': 'Magistère 11 · Actuel', 'number': '11', 'initials': 'IS', 'current': True},
    ]
    return render_template('histoire_reed.html', presidents=presidents)

@app.route('/api/assistant', methods=['POST'])
def reed_assistant_api():
    if assistant_is_rate_limited(client_ip()):
        return jsonify({'error': 'Trop de questions. Réessayez dans une minute.'}), 429
    data = request.get_json(silent=True) or {}
    question = data.get('question', '')
    if not isinstance(question, str) or not question.strip() or len(question) > 500:
        return jsonify({'error': 'Question invalide.'}), 400
    return jsonify(answer_question(question.strip()))

# CORRECTION: Route formulaire logement avec vérification ouverture/fermeture
@app.route('/formulaire', methods=['GET', 'POST'])
def formulaire():
    # Vérifier si les demandes de logement sont ouvertes
    app_status = ApplicationStatus.query.first()
    logement_open = app_status.logement_open if app_status else False
    
    # Si formulaire fermé, afficher la page "fermé"
    if not logement_open:
        return render_template('form.html')
    
    # Traiter le formulaire normalement
    if request.method == 'POST':
        try:
            nom = request.form.get('nom', '').strip()
            prenom = request.form.get('prenom', '').strip()
            adresse = request.form.get('adresse', '').strip()
            telephone = request.form.get('telephone', '').strip()
            email = request.form.get('email', '').strip().lower()
            nouveau_bachelier_value = request.form.get('nouveau_bachelier', '')
            niveau_etude = request.form.get('niveau_etude', '').strip()
            
            # Ne plus utiliser region_universitaire - utiliser etablissement à la place
            etablissement = request.form.get('region_universitaire', 'Dakar').strip()
            
            if not all([nom, prenom, adresse, telephone, email, etablissement]):
                flash('Tous les champs sont obligatoires', 'error')
                return redirect(url_for('formulaire'))

            if nouveau_bachelier_value not in ('oui', 'non'):
                flash('Veuillez indiquer si vous etes nouveau bachelier.', 'error')
                return redirect(url_for('formulaire'))

            nouveau_bachelier = nouveau_bachelier_value == 'oui'
            niveaux_etude_valides = {'L1', 'L2', 'L3', 'M1', 'M2'}
            if not nouveau_bachelier and niveau_etude not in niveaux_etude_valides:
                flash("Veuillez selectionner votre niveau d'etude.", 'error')
                return redirect(url_for('formulaire'))

            if nouveau_bachelier:
                niveau_etude = None
            
            if '@' not in email or '.' not in email:
                flash('Format d\'email invalide', 'error')
                return redirect(url_for('formulaire'))
            
            if not telephone.replace(' ', '').replace('+', '').isdigit():
                flash('Numéro de téléphone invalide', 'error')
                return redirect(url_for('formulaire'))
            
            # CRÉATION - sans region_universitaire
            new_request = StudentRequest(
                nom=nom,
                prenom=prenom,
                adresse=adresse,
                telephone=telephone,
                email=email,
                etablissement=etablissement,  # Utiliser etablissement au lieu de region_universitaire
                nouveau_bachelier=nouveau_bachelier,
                niveau_etude=niveau_etude,
                request_type='logement',
                status='pending'
            )
            
            # Fichiers requis pour le logement
            files_required = {
                'certificat_inscription': 'certificat_inscription',
                'certificat_residence': 'certificat_residence', 
                'demande_manuscrite': 'demande_manuscrite',
                'carte_membre_reed': 'carte_membre_reed',
                'copie_cni': 'copie_cni'
            }
            
            # Vérifier tous les fichiers
            for field, file_key in files_required.items():
                file = request.files.get(file_key)
                if not file or file.filename == '':
                    flash(f'Le fichier {field.replace("_", " ")} est requis', 'error')
                    return redirect(url_for('formulaire'))
                
                if not allowed_pdf_upload(file):
                    flash(f'Le fichier {field.replace("_", " ")} doit être au format PDF uniquement', 'error')
                    return redirect(url_for('formulaire'))
            
            db.session.add(new_request)
            db.session.flush()
            
            # Sauvegarder les fichiers
            for field, file_key in files_required.items():
                file = request.files.get(file_key)
                if file and file.filename and allowed_pdf_upload(file):
                    filename = secure_filename(f"{new_request.id}_{field}.pdf")
                    stored_filename = save_uploaded_file(file, filename)
                    setattr(new_request, field, stored_filename)
            
            db.session.commit()
            
            try:
                send_confirmation_email(email, nom, prenom, new_request.id)
            except Exception as email_error:
                print(f"Erreur programmation email: {email_error}")
            
            flash('Votre demande a été soumise avec succès!', 'success')
            return redirect(url_for('information'))
            
        except Exception as e:
            db.session.rollback()
            print(f"Erreur lors de la soumission: {str(e)}")
            import traceback
            traceback.print_exc()
            flash('Une erreur est survenue. Veuillez réessayer.', 'error')
            return redirect(url_for('formulaire'))
    
    regions_universitaires = [
        'Dakar', 'Thiès', 'Saint-Louis', 'Ziguinchor', 'Kolda',
        'Tambacounda', 'Kaolack', 'Fatick', 'Diourbel', 'Louga',
        'Matam', 'Kédougou', 'Sédhiou'
    ]
    return render_template('forms.html', regions_universitaires=regions_universitaires)

def send_confirmation_email(to_email, nom, prenom, request_id):
    """Envoyer un email de confirmation à l'étudiant"""
    subject = "Confirmation de réception de votre demande"
    message = f"""Cher(e) {prenom} {nom},

Nous accusons réception de votre demande de logement au sein des appartements du REED.

Votre dossier est en cours de traitement et vous serez notifié(e) par email dès qu'une décision sera prise.

Nous vous remercions pour votre confiance et n'oubliez pas de consulter vos emails section Spam.

Cordialement,
La Commission Sociale REED
"""
    
    try:
        thread = threading.Thread(
            target=send_email_async,
            args=(to_email, subject, message)
        )
        thread.daemon = True
        thread.start()
        print(f"✓ Email de confirmation programmé pour {to_email}")
        
    except Exception as email_error:
        print(f"✗ Erreur d'envoi d'email: {email_error}")

@app.route('/admin/login', methods=['GET', 'POST'])
def admin_login():
    if request.method == 'POST':
        ip_address = client_ip()
        if login_is_rate_limited(ip_address):
            flash('Trop de tentatives. Veuillez reessayer dans 15 minutes.', 'error')
            return render_template('admin_login.html'), 429

        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        
        admin_username = app.config['ADMIN_USERNAME']
        admin_password = app.config['ADMIN_PASSWORD']
        
        credentials_configured = bool(admin_username and admin_password)
        if credentials_configured and hmac.compare_digest(username, admin_username) and hmac.compare_digest(password, admin_password):
            session.clear()
            session['admin_logged_in'] = True
            session.permanent = True
            clear_failed_logins(ip_address)
            flash('Connexion réussie!', 'success')
            return redirect(url_for('admin_dashboard'))
        else:
            record_failed_login(ip_address)
            flash('Identifiants incorrects', 'error')
    
    return render_template('admin_login.html')

@app.route('/admin/dashboard')
def admin_dashboard():
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))
    
    try:
        total_count = StudentRequest.query.count()
        pending_count = StudentRequest.query.filter_by(status='pending').count()
        approved_count = StudentRequest.query.filter_by(status='approved').count()
        rejected_count = StudentRequest.query.filter_by(status='rejected').count()
        
        # Statistiques par type de demande
        logement_count = StudentRequest.query.filter_by(request_type='logement').count()
        bourse_count = StudentRequest.query.filter_by(request_type='bourse').count()
        
        # Statistiques par catégorie pour les bourses
        bourse_etudiant_count = StudentRequest.query.filter_by(request_type='bourse', categorie='etudiant').count()
        bourse_eleve_count = StudentRequest.query.filter_by(request_type='bourse', categorie='eleve').count()
        
        # Statistiques par établissement (région pour logement)
        regions_stats = {}
        logement_requests = StudentRequest.query.filter_by(request_type='logement').all()
        for req in logement_requests:
            if hasattr(req, 'region_universitaire') and req.region_universitaire:
                regions_stats[req.region_universitaire] = regions_stats.get(req.region_universitaire, 0) + 1
        
        return render_template('admin_dashboard.html', 
                             requests=[],
                             total_count=total_count,
                             show_request_tables=False,
                             pending_count=pending_count,
                             approved_count=approved_count,
                             rejected_count=rejected_count,
                             regions_stats=regions_stats,
                             logement_count=logement_count,
                             bourse_count=bourse_count,
                             bourse_etudiant_count=bourse_etudiant_count,
                             bourse_eleve_count=bourse_eleve_count)
        
    except Exception as e:
        print(f"Erreur dashboard: {str(e)}")
        import traceback
        traceback.print_exc()
        flash('Erreur de chargement du tableau de bord', 'error')
        return render_template('admin_dashboard.html', 
                             requests=[],
                             total_count=0,
                             show_request_tables=False,
                             pending_count=0,
                             approved_count=0,
                             rejected_count=0,
                             regions_stats={},
                             logement_count=0,
                             bourse_count=0,
                             bourse_etudiant_count=0,
                             bourse_eleve_count=0)

def render_admin_requests(request_type=None):
    """Affiche une liste dédiée de demandes pour éviter un tableau de bord surchargé."""
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))

    query = StudentRequest.query
    if request_type:
        query = query.filter_by(request_type=request_type)
    requests_list = query.order_by(StudentRequest.date_submitted.desc()).all()
    labels = {
        None: ('Toutes les demandes', 'Consultez et traitez l’ensemble des dossiers.'),
        'logement': ('Demandes de logement', 'Dossiers de logement à examiner et à attribuer.'),
        'bourse': ('Demandes de bourse', 'Dossiers de bourse à examiner.'),
    }
    page_title, page_description = labels[request_type]
    return render_template(
        'admin_requests.html',
        requests=requests_list,
        request_type=request_type,
        page_title=page_title,
        page_description=page_description,
    )

@app.route('/admin/demandes')
def admin_requests():
    return render_admin_requests()

@app.route('/admin/logements')
def admin_logement_requests():
    return render_admin_requests('logement')

@app.route('/admin/bourses')
def admin_bourse_requests():
    return render_admin_requests('bourse')

@app.route('/admin/view/<int:request_id>')
def view_request(request_id):
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    try:
        student_request = StudentRequest.query.get_or_404(request_id)
        return render_template('view_request.html', request=student_request)
    except Exception as e:
        flash('Demande non trouvée', 'error')
        return redirect(url_for('admin_dashboard'))

@app.route('/uploads/<path:filename>')
def serve_uploaded_file(filename):
    if not session.get('admin_logged_in'):
        return "Non autorise", 403

    if app.config['USE_SUPABASE_STORAGE']:
        if not filename.startswith('requests/') or '..' in filename.split('/'):
            return "Fichier non trouve", 404
    elif filename != secure_filename(filename):
        return "Fichier non trouve", 404

    """Servir les fichiers uploadés depuis le dossier d'uploads"""
    try:
        bucket = get_storage_bucket()
        if bucket:
            signed_url = bucket.create_signed_url(filename, 60)
            if isinstance(signed_url, dict):
                url = signed_url.get('signedURL') or signed_url.get('signedUrl')
            else:
                url = getattr(signed_url, 'signed_url', None)
            if not url:
                return "Fichier non trouve", 404
            return redirect(url)

        upload_folder = app.config['UPLOAD_FOLDER']
        file_path = os.path.join(upload_folder, filename)
        
        if not os.path.exists(file_path):
            return "Fichier non trouvé", 404
        
        return send_from_directory(upload_folder, filename)
    except Exception as e:
        print(f"Erreur serveur fichier: {str(e)}")
        return "Erreur serveur", 500

@app.route('/check-uploads')
def check_uploads():
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorise'}), 403

    if app.config['USE_SUPABASE_STORAGE']:
        return jsonify({
            'storage': 'supabase',
            'bucket': app.config['SUPABASE_STORAGE_BUCKET'],
            'message': 'Private files are served with signed URLs.'
        })

    """Vérifier les fichiers dans le dossier uploads"""
    upload_folder = app.config['UPLOAD_FOLDER']
    files = []
    
    if os.path.exists(upload_folder):
        for f in os.listdir(upload_folder):
            filepath = os.path.join(upload_folder, f)
            if os.path.isfile(filepath):
                files.append({
                    'name': f,
                    'size': os.path.getsize(filepath),
                    'url': f'/uploads/{f}'
                })
    
    return jsonify({
        'upload_folder': upload_folder,
        'exists': os.path.exists(upload_folder),
        'files': files,
        'total': len(files)
    })

@app.route('/admin/update_status/<int:request_id>', methods=['POST'])
def update_status(request_id):
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorisé'}), 401
    
    try:
        student_request = StudentRequest.query.get_or_404(request_id)
        data = request.get_json(silent=True)
        
        if not data:
            return jsonify({'error': 'Données JSON requises'}), 400
        
        status = data.get('status')
        notes = data.get('notes', '')
        if not isinstance(notes, str) or len(notes) > 2000:
            return jsonify({'error': 'Notes invalides'}), 400
        
        if status in ['pending', 'approved', 'rejected']:
            old_status = student_request.status
            student_request.status = status
            if student_request.request_type == 'logement' and status != 'approved':
                student_request.admission_published = False
            student_request.admin_notes = notes
            student_request.date_processed = datetime.utcnow()
            db.session.commit()
            
            if old_status != status:
                send_status_email(student_request, status, notes)
            
            return jsonify({'success': True, 'message': 'Statut mis à jour'})
        else:
            return jsonify({'error': 'Statut invalide'}), 400
    
    except Exception:
        db.session.rollback()
        return jsonify({'error': 'Erreur interne du serveur'}), 500

@app.route('/admin/approve-request/<int:request_id>', methods=['POST'])
def approve_request(request_id):
    """Approve a request directly from its administrative detail page."""
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))

    student_request = StudentRequest.query.get_or_404(request_id)
    try:
        was_approved = student_request.status == 'approved'
        student_request.status = 'approved'
        student_request.date_processed = datetime.utcnow()
        if student_request.request_type == 'logement':
            student_request.admission_published = False
        db.session.commit()
        if not was_approved:
            send_status_email(student_request, 'approved', '')
        flash('Demande approuvée. Vous pouvez maintenant saisir l’attribution.', 'success')
    except Exception:
        db.session.rollback()
        flash('Impossible d’approuver cette demande.', 'error')
    return redirect(url_for('view_request', request_id=request_id))

@app.route('/admin/logement-allocation/<int:request_id>', methods=['POST'])
def update_logement_allocation(request_id):
    """Attribue un appartement et une chambre à une demande logement approuvée."""
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))

    student_request = StudentRequest.query.get_or_404(request_id)
    if student_request.request_type != 'logement':
        flash('Cette attribution concerne uniquement une demande de logement.', 'error')
        return redirect(url_for('view_request', request_id=request_id))
    if student_request.status != 'approved':
        flash('La demande doit être approuvée avant l’attribution du logement.', 'error')
        return redirect(url_for('view_request', request_id=request_id))

    appartement = request.form.get('appartement', '').strip()
    chambre = request.form.get('chambre', '').strip()
    if len(appartement) > 100 or len(chambre) > 100:
        flash('Appartement ou chambre invalide.', 'error')
        return redirect(url_for('view_request', request_id=request_id))

    try:
        student_request.appartement = appartement or None
        student_request.chambre = chambre or None
        student_request.admission_published = False
        db.session.commit()
        flash('Attribution enregistrée. Publiez maintenant l’admission pour l’afficher sur la liste publique.', 'success')
    except Exception:
        db.session.rollback()
        flash('Impossible d’enregistrer l’attribution.', 'error')
    return redirect(url_for('view_request', request_id=request_id))

@app.route('/admin/logement-publish/<int:request_id>', methods=['POST'])
def publish_logement_admission(request_id):
    """Publish a fully allocated approved housing request on the public admitted list."""
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))

    student_request = StudentRequest.query.get_or_404(request_id)
    if student_request.request_type != 'logement' or student_request.status != 'approved':
        flash('Seule une demande de logement approuvée peut être publiée.', 'error')
    elif not student_request.appartement or not student_request.chambre:
        flash('Renseignez l’appartement et la chambre avant de publier l’admission.', 'error')
    else:
        try:
            student_request.admission_published = True
            db.session.commit()
            flash('Admission publiée dans la liste publique des admis.', 'success')
        except Exception:
            db.session.rollback()
            flash('Impossible de publier cette admission.', 'error')
    return redirect(url_for('view_request', request_id=request_id))

def send_status_email(student, status, notes):
    """Envoyer un email à l'étudiant concernant le statut de sa demande"""
    if not student.email:
        return
    
    if status == 'approved':
        subject = "Félicitations ! Votre demande a été acceptée"
        message = f"""Cher(e) {student.prenom} {student.nom},

Nous avons le plaisir de vous informer que votre demande a été approuvée.

Bienvenue dans notre communauté !

"""
    elif status == 'rejected':
        subject = "Décision concernant votre demande"
        message = f"""Cher(e) {student.prenom} {student.nom},

Après examen de votre demande, nous regrettons de vous informer qu'elle n'a pas pu être acceptée pour le moment.

"""
    else:
        subject = "Mise à jour sur votre demande"
        message = f"""Cher(e) {student.prenom} {student.nom},

Votre demande est actuellement en cours de traitement par notre équipe.

Nous vous contacterons dès que nous aurons une décision.

"""
    
    if notes:
        message += f"\nNote: {notes}\n"
    
    message += """
Merci pour votre compréhension.

Cordialement,
La Commission Sociale REED
"""
    
    try:
        thread = threading.Thread(
            target=send_email_async,
            args=(student.email, subject, message)
        )
        thread.daemon = True
        thread.start()
        print(f"✓ Email de statut programmé pour {student.email}")
    except Exception as e:
        print(f"✗ Erreur d'envoi d'email de statut: {e}")

@app.route('/admin/send_email', methods=['POST'])
def send_email():
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorisé'}), 401
    
    try:
        data = request.get_json(silent=True)
        
        if not data:
            return jsonify({'error': 'Données JSON requises'}), 400
        
        recipient_type = data.get('recipient_type', 'all')
        subject = data.get('subject', '').strip()
        message = data.get('message', '').strip()
        custom_emails = data.get('custom_emails', [])
        selected_ids = data.get('selected_ids', [])
        
        if not subject or not message or len(subject) > 160 or len(message) > 5000:
            return jsonify({'error': 'Sujet et message sont requis'}), 400
        
        emails_list = []
        recipients = []
        
        try:
            if recipient_type == 'approved':
                recipients = StudentRequest.query.filter_by(status='approved').all()
                emails_list = [s.email for s in recipients if s.email]
            elif recipient_type == 'rejected':
                recipients = StudentRequest.query.filter_by(status='rejected').all()
                emails_list = [s.email for s in recipients if s.email]
            elif recipient_type == 'pending':
                recipients = StudentRequest.query.filter_by(status='pending').all()
                emails_list = [s.email for s in recipients if s.email]
            elif recipient_type == 'selected' and selected_ids:
                recipients = StudentRequest.query.filter(StudentRequest.id.in_(selected_ids)).all()
                emails_list = [s.email for s in recipients if s.email]
            elif recipient_type == 'custom' and custom_emails:
                emails_list = [email.strip() for email in custom_emails if email.strip()]
                recipients = []
            else:
                recipients = StudentRequest.query.all()
                emails_list = [s.email for s in recipients if s.email]
        except Exception as db_error:
            print(f"Erreur DB: {str(db_error)}")
            return jsonify({'error': 'Erreur base de données'}), 500
        
        valid_emails = [email for email in emails_list if email and '@' in email and '.' in email]
        
        if not valid_emails:
            return jsonify({'error': 'Aucun destinataire valide trouvé'}), 400
        
        valid_emails = valid_emails[:10]
        sent_count = 0
        
        for email in valid_emails:
            try:
                personalized_message = message
                if recipient_type in ['approved', 'rejected', 'pending', 'selected', 'all'] and recipients:
                    student = next((s for s in recipients if s.email == email), None)
                    if student:
                        personalized_message = message.replace('{nom}', student.nom or '')
                        personalized_message = personalized_message.replace('{prenom}', student.prenom or '')
                        personalized_message = personalized_message.replace('{id}', str(student.id))
                        if student.date_submitted:
                            personalized_message = personalized_message.replace('{date}', student.date_submitted.strftime('%d/%m/%Y'))
                
                thread = threading.Thread(
                    target=send_email_async,
                    args=(email, subject, personalized_message)
                )
                thread.daemon = True
                thread.start()
                sent_count += 1
                time.sleep(0.3)
                    
            except Exception as e:
                print(f"Erreur pour {email}: {str(e)}")
        
        response_data = {
            'success': True, 
            'message': f'Envoi lancé pour {sent_count} email(s).',
            'sent_count': sent_count,
            'total_count': len(valid_emails)
        }
        
        return jsonify(response_data)
    
    except Exception as e:
        print(f"Erreur générale send_email: {str(e)}")
        return jsonify({'error': 'Erreur interne du serveur'}), 500

@app.route('/admin/download_report')
def download_report():
    """Générer un rapport PDF"""
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    try:
        buffer = io.BytesIO()
        p = canvas.Canvas(buffer, pagesize=letter)
        width, height = letter
        
        p.setFont("Helvetica-Bold", 16)
        p.setFillColor(HexColor("#1E3A8A"))
        p.drawString(1*inch, height - 1*inch, "Rapport des Demandes - REED")
        
        p.setFont("Helvetica", 10)
        p.setFillColor(HexColor("#666666"))
        p.drawString(1*inch, height - 1.2*inch, f"Généré le: {datetime.now().strftime('%d/%m/%Y %H:%M')}")
        
        y_position = height - 2*inch
        
        p.setFont("Helvetica-Bold", 12)
        p.setFillColor(HexColor("#1E3A8A"))
        p.drawString(1*inch, y_position, "Statistiques:")
        
        y_position -= 0.25*inch
        p.setFont("Helvetica", 10)
        p.setFillColor(HexColor("#000000"))
        
        total = StudentRequest.query.count()
        pending = StudentRequest.query.filter_by(status='pending').count()
        approved = StudentRequest.query.filter_by(status='approved').count()
        rejected = StudentRequest.query.filter_by(status='rejected').count()
        
        stats = [
            f"Total des demandes: {total}",
            f"En attente: {pending}",
            f"Approuvées: {approved}",
            f"Rejetées: {rejected}"
        ]
        
        for stat in stats:
            p.drawString(1.2*inch, y_position, stat)
            y_position -= 0.2*inch
        
        y_position -= 0.3*inch
        p.setFont("Helvetica-Bold", 12)
        p.setFillColor(HexColor("#1E3A8A"))
        p.drawString(1*inch, y_position, "Liste des Demandes:")
        
        y_position -= 0.3*inch
        p.setFont("Helvetica", 8)
        
        p.setFillColor(HexColor("#FBBF24"))
        p.rect(1*inch, y_position - 0.1*inch, 6.5*inch, 0.25*inch, fill=1, stroke=0)
        p.setFillColor(HexColor("#000000"))
        headers = ["ID", "Nom", "Prénom", "Email", "Statut", "Date"]
        col_widths = [0.5, 1.5, 1.5, 2, 1, 1]
        
        x_position = 1*inch
        for header, width in zip(headers, col_widths):
            p.drawString(x_position + 0.1*inch, y_position, header)
            x_position += width*inch
        
        y_position -= 0.3*inch
        
        requests = StudentRequest.query.order_by(StudentRequest.date_submitted.desc()).all()
        for req in requests:
            if y_position < 1*inch:
                p.showPage()
                p.setFont("Helvetica", 8)
                y_position = height - 1*inch
            
            row_data = [
                str(req.id),
                req.nom,
                req.prenom,
                req.email[:20] + "..." if len(req.email) > 20 else req.email,
                req.status,
                req.date_submitted.strftime('%d/%m/%y') if req.date_submitted else ''
            ]
            
            x_position = 1*inch
            for data, width in zip(row_data, col_widths):
                p.drawString(x_position + 0.1*inch, y_position, str(data))
                x_position += width*inch
            
            y_position -= 0.2*inch
        
        p.save()
        buffer.seek(0)
        
        return send_file(
            buffer,
            as_attachment=True,
            download_name=f"rapport_reed_{datetime.now().strftime('%Y%m%d')}.pdf",
            mimetype='application/pdf'
        )
    
    except Exception as e:
        flash(f'Erreur lors de la génération du rapport: {str(e)}', 'error')
        return redirect(url_for('admin_dashboard'))

@app.route('/test-sendgrid', methods=['POST'])
def test_sendgrid():
    if not session.get('admin_logged_in'):
        return "Non autorise", 403

    """Route pour tester SendGrid"""
    try:
        test_email = "commissionsociale.reed@gmail.com"
        subject = "Test SendGrid"
        message = "Test réussi si vous recevez ce message."
        
        success = send_email_sendgrid(test_email, subject, message)
        
        if success:
            return "✓ Test SendGrid réussi"
        else:
            return "✗ Test SendGrid échoué"
    
    except Exception as e:
        return f"Erreur: {str(e)}"

@app.route('/admin/test-email', methods=['GET', 'POST'])
def admin_test_email():
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    if request.method == 'POST':
        email = request.form.get('email', '').strip()
        if email:
            success = send_email_sendgrid(
                email, 
                "Test d'email - REED", 
                "Ceci est un email de test depuis votre application sur Render."
            )
            
            if success:
                flash('✓ Test envoyé avec succès', 'success')
            else:
                flash('✗ Échec de l\'envoi', 'error')
        
        return redirect(url_for('admin_test_email'))
    
    return '''
    <div style="padding: 20px; max-width: 500px; margin: 0 auto;">
        <h2>Tester SendGrid</h2>
        <form method="POST">
            <input type="email" name="email" placeholder="email@exemple.com" required style="width:100%;padding:8px;margin:10px 0;">
            <button type="submit" style="padding:10px 20px;">Envoyer test</button>
        </form>
    </div>
    '''

@app.route('/admin/email_compose')
def email_compose():
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    return render_template('email_compose.html')

@app.route('/admin/api/students')
def api_students():
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorisé'}), 401
    
    try:
        students = StudentRequest.query.all()
        students_data = []
        for student in students:
            students_data.append({
                'id': student.id,
                'nom': student.nom,
                'prenom': student.prenom,
                'email': student.email,
                'status': student.status
            })
        return jsonify(students_data)
    except Exception as e:
        return jsonify({'error': 'Erreur interne du serveur'}), 500

@app.route('/admin/api/stats')
def api_stats():
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorisé'}), 401
    
    try:
        stats = {
            'total': StudentRequest.query.count(),
            'approved': StudentRequest.query.filter_by(status='approved').count(),
            'rejected': StudentRequest.query.filter_by(status='rejected').count(),
            'pending': StudentRequest.query.filter_by(status='pending').count()
        }
        return jsonify(stats)
    except Exception as e:
        return jsonify({'error': 'Erreur interne du serveur'}), 500

@app.route('/admin/delete_request/<int:request_id>', methods=['POST'])
def delete_request(request_id):
    """Supprimer une demande"""
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorisé'}), 401
    
    try:
        student_request = StudentRequest.query.get_or_404(request_id)
        
        files_to_delete = [
            student_request.certificat_inscription,
            student_request.certificat_residence,
            student_request.demande_manuscrite,
            student_request.carte_membre_reed,
            student_request.copie_cni
        ]
        delete_uploaded_files(files_to_delete)
        
        for filename in files_to_delete:
            if filename:
                filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                        print(f"✓ Fichier supprimé: {filename}")
                    except Exception as e:
                        print(f"✗ Erreur suppression fichier {filename}: {str(e)}")
        
        db.session.delete(student_request)
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': f'Demande #{request_id} supprimée avec succès'
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Erreur interne du serveur'}), 500

@app.route('/admin/delete_requests', methods=['POST'])
def delete_requests():
    """Supprimer plusieurs demandes"""
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorisé'}), 401
    
    try:
        data = request.get_json(silent=True)
        
        if not data:
            return jsonify({'error': 'Données JSON requises'}), 400
        
        request_ids = data.get('request_ids', [])
        
        if (not isinstance(request_ids, list) or not request_ids or len(request_ids) > 100
                or any(not isinstance(request_id, int) for request_id in request_ids)):
            return jsonify({'error': 'Aucune demande sélectionnée'}), 400
        
        deleted_count = 0
        error_count = 0
        
        for request_id in request_ids:
            try:
                student_request = StudentRequest.query.get(request_id)
                if student_request:
                    files_to_delete = [
                        student_request.certificat_inscription,
                        student_request.certificat_residence,
                        student_request.demande_manuscrite,
                        student_request.carte_membre_reed,
                        student_request.copie_cni
                    ]
                    delete_uploaded_files(files_to_delete)
                    
                    for filename in files_to_delete:
                        if filename:
                            filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                            if os.path.exists(filepath):
                                os.remove(filepath)
                    
                    db.session.delete(student_request)
                    deleted_count += 1
                    
            except Exception as e:
                error_count += 1
                print(f"Erreur suppression demande {request_id}: {str(e)}")
        
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': f'{deleted_count} demande(s) supprimée(s)',
            'deleted_count': deleted_count,
            'error_count': error_count
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Erreur interne du serveur'}), 500

@app.route('/admin/delete_all_requests', methods=['POST'])
def delete_all_requests():
    """Supprimer toutes les demandes (ATTENTION: action irréversible)"""
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorisé'}), 401
    
    try:
        data = request.get_json(silent=True)
        if not data or not data.get('confirm'):
            return jsonify({'error': 'Confirmation requise'}), 400
        
        all_requests = StudentRequest.query.all()
        deleted_count = 0
        
        for student_request in all_requests:
            try:
                files_to_delete = [
                    student_request.certificat_inscription,
                    student_request.certificat_residence,
                    student_request.demande_manuscrite,
                    student_request.carte_membre_reed,
                    student_request.copie_cni
                ]
                delete_uploaded_files(files_to_delete)
                
                for filename in files_to_delete:
                    if filename:
                        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                        if os.path.exists(filepath):
                            os.remove(filepath)
                
                db.session.delete(student_request)
                deleted_count += 1
                
            except Exception as e:
                print(f"Erreur suppression demande {student_request.id}: {str(e)}")
        
        db.session.commit()
        
        return jsonify({
            'success': True,
            'message': f'Toutes les demandes ({deleted_count}) ont été supprimées',
            'deleted_count': deleted_count
        })
        
    except Exception:
        db.session.rollback()
        return jsonify({'error': 'Erreur interne du serveur'}), 500

@app.route('/debug')
def debug():
    if not session.get('admin_logged_in'):
        return jsonify({'error': 'Non autorise'}), 403

    """Route de débogage"""
    info = {
        'database_configured': 'OK' if db else 'ERROR',
        'upload_folder_exists': os.path.exists(app.config['UPLOAD_FOLDER']),
        'sendgrid_key_set': 'YES' if app.config['SENDGRID_API_KEY'] else 'NO',
        'storage_backend': 'supabase' if app.config['USE_SUPABASE_STORAGE'] else 'local'
    }
    return jsonify(info)

@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_logged_in', None)
    flash('Déconnexion réussie', 'success')
    return redirect(url_for('admin_login'))

@app.route('/ping')
def ping():
    """Route pour le keep-alive"""
    return jsonify({
        'status': 'alive',
        'timestamp': datetime.utcnow().isoformat(),
        'service': 'REED-app'
    }), 200

@app.route('/health')
def health():
    """Route de santé"""
    try:
        StudentRequest.query.first()
        db_status = 'OK'
    except:
        db_status = 'ERROR'
    
    return jsonify({
        'status': 'healthy',
        'database': db_status,
        'timestamp': datetime.utcnow().isoformat(),
        'service': 'REED-app'
    }), 200

@app.route('/admis')
def admis():
    try:
        admis_list = (StudentRequest.query
                       .filter_by(request_type='logement', status='approved', admission_published=True)
                       .order_by(StudentRequest.nom.asc(), StudentRequest.prenom.asc())
                       .all())
        return render_template('admis.html', admis=admis_list)
    except Exception:
        return render_template('admis.html', admis=[])

@app.route('/bourse_info')
def bourse_info_page():
    """Page d'information après soumission de la demande de bourse"""
    return render_template('bourse_info.html')
# CORRECTION: Route bourse - redirige vers formulaire si ouvert, sinon page fermée
@app.route('/bourse')
def bourse_info():
    """Page d'information sur les bourses"""
    app_status = ApplicationStatus.query.first()
    bourse_open = app_status.bourse_open if app_status else False
    
    if bourse_open:
        # Si ouvert, rediriger vers le formulaire
        return redirect(url_for('formulaire_bourse'))
    else:
        # Si fermé, afficher la page "fermé"
        return render_template('forms_bourse.html', bourse_open=bourse_open)

@app.route('/formulaire_bourse', methods=['GET', 'POST'])
def formulaire_bourse():
    """Formulaire de demande de bourse"""
    app_status = ApplicationStatus.query.first()
    if not app_status or not app_status.bourse_open:
        flash('Les demandes de bourses ne sont pas ouvertes pour le moment.', 'error')
        return redirect(url_for('bourse_info'))
    
    if request.method == 'POST':
        try:
            nom = request.form.get('nom', '').strip()
            prenom = request.form.get('prenom', '').strip()
            adresse = request.form.get('adresse', '').strip()
            telephone = request.form.get('telephone', '').strip()
            email = request.form.get('email', '').strip().lower()
            etablissement = request.form.get('etablissement', '').strip()
            categorie = request.form.get('categorie', 'etudiant').strip()
            date_naissance = request.form.get('date_naissance', '').strip()  
            lieu_naissance = request.form.get('lieu_naissance', '').strip()
            
            if not all([nom, prenom, adresse, telephone, email, etablissement]):
                flash('Tous les champs sont obligatoires', 'error')
                return redirect(url_for('formulaire_bourse'))
            
            if '@' not in email or '.' not in email:
                flash('Format d\'email invalide', 'error')
                return redirect(url_for('formulaire_bourse'))
            
            if not telephone.replace(' ', '').replace('+', '').isdigit():
                flash('Numéro de téléphone invalide', 'error')
                return redirect(url_for('formulaire_bourse'))
            
            new_request = StudentRequest(
                nom=nom,
                prenom=prenom,
                adresse=adresse,
                telephone=telephone,
                email=email,
                etablissement=etablissement,
                categorie=categorie,
                date_naissance=date_naissance,
                lieu_naissance=lieu_naissance,
                request_type='bourse',
                status='pending'
            )
            
            # Gestion des fichiers selon la catégorie
            if categorie == 'etudiant':
                files_required = {
                    'demande_manuscrite': 'demande_manuscrite',
                    'certificat_inscription': 'certificat_inscription',
                    'copie_cni': 'copie_cni',
                    'certificat_residence': 'certificat_residence',
                    'carte_membre_reed': 'carte_membre_reed'
                }
            else:  # eleve
                files_required = {
                    'demande_manuscrite': 'demande_manuscrite',
                    'certificat_scolarite': 'certificat_scolarite',
                    'bulletin_s2': 'bulletin_s2',
                    'certificat_residence': 'certificat_residence',
                    'carte_membre_reed': 'carte_membre_reed'
                }
            
            # Vérifier tous les fichiers
            for field, file_key in files_required.items():
                file = request.files.get(file_key)
                if not file or file.filename == '':
                    flash(f'Le fichier {field.replace("_", " ")} est requis', 'error')
                    return redirect(url_for('formulaire_bourse'))
                
                if not allowed_upload(file):
                    flash(f'Le fichier {field.replace("_", " ")} doit être au format PDF, PNG ou JPG', 'error')
                    return redirect(url_for('formulaire_bourse'))
            
            db.session.add(new_request)
            db.session.flush()
            
            for field, file_key in files_required.items():
                file = request.files.get(file_key)
                if file and file.filename and allowed_upload(file):
                    ext = file.filename.rsplit('.', 1)[1].lower()
                    filename = secure_filename(f"{new_request.id}_{field}.{ext}")
                    stored_filename = save_uploaded_file(file, filename)
                    setattr(new_request, field, stored_filename)
            
            db.session.commit()
            
            # Envoi de l'email de confirmation
            try:
                send_confirmation_email_bourse(email, nom, prenom, new_request.id)
            except Exception as email_error:
                print(f"Erreur programmation email: {email_error}")
            
            flash('Votre demande de bourse a été soumise avec succès!', 'success')
            return redirect(url_for('bourse_info_page'))
            
        except Exception as e:
            db.session.rollback()
            print(f"Erreur lors de la soumission: {str(e)}")
            import traceback
            traceback.print_exc()
            flash('Une erreur est survenue. Veuillez réessayer.', 'error')
            return redirect(url_for('formulaire_bourse'))
    
    return render_template('form_bourse.html')

def send_confirmation_email_bourse(to_email, nom, prenom, request_id):
    """Envoyer un email de confirmation pour demande de bourse"""
    subject = "Confirmation de réception de votre demande de bourse"
    message = f"""Cher(e) {prenom} {nom},

Nous accusons réception de votre demande de bourse au sein du REED.

Votre dossier est en cours de traitement et vous serez notifié(e) par email dès qu'une décision sera prise.

Nous vous remercions pour votre confiance et n'oubliez pas de consulter vos emails section Spam.

Cordialement,
La Commission Sociale REED
"""
    
    try:
        thread = threading.Thread(
            target=send_email_async,
            args=(to_email, subject, message)
        )
        thread.daemon = True
        thread.start()
        print(f"✓ Email de confirmation bourse programmé pour {to_email}")
        
    except Exception as email_error:
        print(f"✗ Erreur d'envoi d'email: {email_error}")

@app.route('/admin/application_status', methods=['GET', 'POST'])
def admin_application_status():
    """Gérer l'ouverture/fermeture des demandes de logement et bourse"""
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))
    
    app_status = ApplicationStatus.query.first()
    
    if request.method == 'POST':
        try:
            logement_open = request.form.get('logement_open') == 'on'
            bourse_open = request.form.get('bourse_open') == 'on'
            
            if not app_status:
                app_status = ApplicationStatus(
                    logement_open=logement_open,
                    bourse_open=bourse_open
                )
                db.session.add(app_status)
            else:
                app_status.logement_open = logement_open
                app_status.bourse_open = bourse_open
            
            db.session.commit()
            flash('Statut des demandes mis à jour avec succès', 'success')
            return redirect(url_for('admin_application_status'))
        except Exception as e:
            db.session.rollback()
            flash(f'Erreur lors de la mise à jour: {str(e)}', 'error')
    
    logement_count = StudentRequest.query.filter_by(request_type='logement').count()
    bourse_count = StudentRequest.query.filter_by(request_type='bourse').count()
    logement_pending = StudentRequest.query.filter_by(request_type='logement', status='pending').count()
    bourse_pending = StudentRequest.query.filter_by(request_type='bourse', status='pending').count()
    logement_ready_to_publish = (StudentRequest.query
                                  .filter_by(request_type='logement', status='approved', admission_published=False)
                                  .filter(StudentRequest.appartement.isnot(None), StudentRequest.chambre.isnot(None))
                                  .filter(StudentRequest.appartement != '', StudentRequest.chambre != '')
                                  .count())
    logement_published = StudentRequest.query.filter_by(
        request_type='logement', status='approved', admission_published=True
    ).count()
    
    return render_template('admin_application_status.html', 
                         app_status=app_status,
                         logement_count=logement_count,
                         bourse_count=bourse_count,
                         logement_pending=logement_pending,
                         bourse_pending=bourse_pending,
                         logement_ready_to_publish=logement_ready_to_publish,
                         logement_published=logement_published)

@app.route('/admin/logement-publish-all', methods=['POST'])
def publish_all_logement_admissions():
    """Publish every approved housing request with a complete allocation at once."""
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))
    try:
        ready_requests = (StudentRequest.query
                          .filter_by(request_type='logement', status='approved', admission_published=False)
                          .filter(StudentRequest.appartement.isnot(None), StudentRequest.chambre.isnot(None))
                          .filter(StudentRequest.appartement != '', StudentRequest.chambre != '')
                          .all())
        for student_request in ready_requests:
            student_request.admission_published = True
        db.session.commit()
        flash(f'{len(ready_requests)} admission(s) logement publiée(s) dans la liste publique.', 'success')
    except Exception:
        db.session.rollback()
        flash('Impossible de publier les admissions sélectionnées.', 'error')
    return redirect(url_for('admin_application_status'))

@app.route('/admin/reset-campaign/<request_type>', methods=['POST'])
def reset_campaign(request_type):
    """Permanently remove one completed campaign and its stored attachments."""
    if not session.get('admin_logged_in'):
        flash('Veuillez vous connecter', 'error')
        return redirect(url_for('admin_login'))
    if request_type not in {'logement', 'bourse'}:
        flash('Campagne invalide.', 'error')
        return redirect(url_for('admin_application_status'))

    expected_confirmation = f'SUPPRIMER {request_type.upper()}'
    if request.form.get('confirmation', '').strip().upper() != expected_confirmation:
        flash(f'Confirmation incorrecte. Saisissez exactement « {expected_confirmation} ».', 'error')
        return redirect(url_for('admin_application_status'))

    requests_to_remove = StudentRequest.query.filter_by(request_type=request_type).all()
    filenames = []
    for student_request in requests_to_remove:
        filenames.extend([
            student_request.certificat_inscription, student_request.certificat_residence,
            student_request.demande_manuscrite, student_request.carte_membre_reed,
            student_request.copie_cni, student_request.certificat_scolarite,
            student_request.bulletin_s2,
        ])
        db.session.delete(student_request)
    app_status = ApplicationStatus.query.first()
    if app_status:
        setattr(app_status, f'{request_type}_open', False)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        flash('La réinitialisation a échoué. Les dépôts ont été conservés.', 'error')
        return redirect(url_for('admin_application_status'))

    try:
        delete_uploaded_files(filenames)
        flash(f'Campagne {request_type} réinitialisée : {len(requests_to_remove)} ancien(s) dépôt(s) et leurs documents ont été supprimés.', 'success')
    except Exception:
        flash(f'Les {len(requests_to_remove)} dépôts {request_type} ont été supprimés et la campagne fermée, mais certains documents doivent être vérifiés dans le stockage.', 'warning')
    return redirect(url_for('admin_application_status'))

@app.route('/admin/export/logement/pdf')
def export_logement_pdf():
    """Exporter la liste des demandes de logement en PDF"""
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    import io
    
    # Récupérer les données
    logements = StudentRequest.query.filter_by(request_type='logement').order_by(StudentRequest.date_submitted.desc()).all()
    
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=0.8*cm, leftMargin=0.8*cm, topMargin=1*cm, bottomMargin=1*cm)
    elements = []
    
    # Styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'], fontSize=16, alignment=1, spaceAfter=20)
    header_style = ParagraphStyle('Header', parent=styles['Normal'], fontSize=8, textColor=colors.white)
    cell_style = ParagraphStyle('Cell', parent=styles['Normal'], fontSize=7)
    
    # Titre
    elements.append(Paragraph("Liste des demandes de logement", title_style))
    elements.append(Paragraph(f"Généré le {datetime.now().strftime('%d/%m/%Y à %H:%M')}", styles['Normal']))
    elements.append(Spacer(1, 10))
    
    # Données du tableau
    data = [['ID', 'Nom', 'Prénom', 'Email', 'Téléphone', 'Profil', 'Statut', 'Date']]
    
    for req in logements:
        status = "En attente" if req.status == 'pending' else ("Approuvé" if req.status == 'approved' else "Rejeté")
        data.append([
            str(req.id), req.nom, req.prenom, req.email, req.telephone,
            'Nouveau bachelier' if req.nouveau_bachelier else (req.niveau_etude or 'Non renseigné'), status,
            req.date_submitted.strftime('%d/%m/%Y')
        ])
    
    # Créer le tableau
    table = Table(data, repeatRows=1, colWidths=[.8*cm, 2.1*cm, 2.1*cm, 4.3*cm, 2.6*cm, 3*cm, 2*cm, 1.8*cm])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 8),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('FONTSIZE', (0, 1), (-1, -1), 7),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    
    elements.append(table)
    doc.build(elements)
    buffer.seek(0)
    
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f'liste_logement_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf',
        mimetype='application/pdf'
    )

@app.route('/admin/export/bourse/pdf')
def export_bourse_pdf():
    """Exporter la liste des demandes de bourse en PDF (élèves et étudiants séparés)"""
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    import io
    
    # Récupérer les données séparément
    etudiants = StudentRequest.query.filter_by(request_type='bourse', categorie='etudiant').order_by(StudentRequest.nom).all()
    eleves = StudentRequest.query.filter_by(request_type='bourse', categorie='eleve').order_by(StudentRequest.nom).all()
    
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, 
                           rightMargin=1.5*cm, leftMargin=1.5*cm, 
                           topMargin=1.5*cm, bottomMargin=1.5*cm)
    elements = []
    
    # Styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'], 
                                  fontSize=18, alignment=1, spaceAfter=20, 
                                  textColor=colors.HexColor('#1E3A8A'))
    subtitle_style = ParagraphStyle('Subtitle', parent=styles['Heading2'], 
                                     fontSize=14, alignment=1, spaceAfter=15)
    stats_style = ParagraphStyle('Stats', parent=styles['Normal'], 
                                  fontSize=11, alignment=0, spaceAfter=8)
    
    date_str = datetime.now().strftime('%d/%m/%Y à %H:%M')
    total = len(etudiants) + len(eleves)
    
    # ==================== PAGE 1 : RÉSUMÉ ====================
    elements.append(Paragraph("Rapport des demandes de bourse", title_style))
    elements.append(Paragraph(f"Généré le {date_str}", styles['Normal']))
    elements.append(Spacer(1, 15))
    
    # Résumé statistique
    elements.append(Paragraph("Résumé des demandes", styles['Heading2']))
    elements.append(Spacer(1, 10))
    
    # Tableau récapitulatif
    summary_data = [
        ['Catégorie', 'Total', 'En attente', 'Approuvés', 'Rejetés'],
        ['Étudiants', str(len(etudiants)), 
         str(len([e for e in etudiants if e.status == 'pending'])),
         str(len([e for e in etudiants if e.status == 'approved'])),
         str(len([e for e in etudiants if e.status == 'rejected']))],
        ['Élèves', str(len(eleves)),
         str(len([e for e in eleves if e.status == 'pending'])),
         str(len([e for e in eleves if e.status == 'approved'])),
         str(len([e for e in eleves if e.status == 'rejected']))],
        ['Total', str(total),
         str(len([r for r in etudiants+eleves if r.status == 'pending'])),
         str(len([r for r in etudiants+eleves if r.status == 'approved'])),
         str(len([r for r in etudiants+eleves if r.status == 'rejected']))]
    ]
    
    summary_table = Table(summary_data, colWidths=[4*cm, 2*cm, 2.5*cm, 2.5*cm, 2.5*cm])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1E3A8A')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('BACKGROUND', (0, 1), (-1, -2), colors.beige),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#E5E7EB')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('FONTSIZE', (0, 1), (-1, -1), 9),
    ]))
    
    elements.append(summary_table)
    elements.append(Spacer(1, 20))
    
    # ==================== PAGE 2 : ÉTUDIANTS ====================
    elements.append(PageBreak())
    elements.append(Paragraph("Demandes de bourse - Étudiants", subtitle_style))
    elements.append(Spacer(1, 10))
    
    if etudiants:
        data = [['ID', 'Nom', 'Prénom', 'Email', 'Téléphone', 'Établissement', 'Statut', 'Date']]
        for req in etudiants:
            status = "En attente" if req.status == 'pending' else ("Approuvé" if req.status == 'approved' else "Rejeté")
            data.append([
                str(req.id), req.nom, req.prenom, req.email, req.telephone,
                req.etablissement or '-', status,
                req.date_submitted.strftime('%d/%m/%Y')
            ])
        
        table = Table(data, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#10B981')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(table)
        elements.append(Spacer(1, 10))
        elements.append(Paragraph(f"Total : {len(etudiants)} étudiant(s)", styles['Normal']))
    else:
        elements.append(Paragraph("Aucune demande de bourse pour les étudiants.", styles['Normal']))
    
    # ==================== PAGE 3 : ÉLÈVES ====================
    elements.append(PageBreak())
    elements.append(Paragraph("Demandes de bourse - Élèves", subtitle_style))
    elements.append(Spacer(1, 10))
    
    if eleves:
        data = [['ID', 'Nom', 'Prénom', 'Email', 'Téléphone', 'Établissement', 'Statut', 'Date']]
        for req in eleves:
            status = "En attente" if req.status == 'pending' else ("Approuvé" if req.status == 'approved' else "Rejeté")
            data.append([
                str(req.id), req.nom, req.prenom, req.email, req.telephone,
                req.etablissement or '-', status,
                req.date_submitted.strftime('%d/%m/%Y')
            ])
        
        table = Table(data, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F59E0B')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        elements.append(table)
        elements.append(Spacer(1, 10))
        elements.append(Paragraph(f"Total : {len(eleves)} élève(s)", styles['Normal']))
    else:
        elements.append(Paragraph("Aucune demande de bourse pour les élèves.", styles['Normal']))
    
    doc.build(elements)
    buffer.seek(0)
    
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f'liste_bourse_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf',
        mimetype='application/pdf'
    )

@app.route('/admin/export/admis_logement/pdf')
def export_admis_logement_pdf():
    """Exporter la liste des admis au logement en PDF"""
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    import io
    
    # Récupérer les données
    admis = (StudentRequest.query
             .filter_by(request_type='logement', status='approved', admission_published=True)
             .order_by(StudentRequest.nom)
             .all())
    
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=0.8*cm, leftMargin=0.8*cm, topMargin=1*cm, bottomMargin=1*cm)
    elements = []
    
    # Styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'], fontSize=16, alignment=1, spaceAfter=20)
    
    # Titre
    elements.append(Paragraph("Liste des admis - Logement", title_style))
    elements.append(Paragraph(f"Généré le {datetime.now().strftime('%d/%m/%Y à %H:%M')}", styles['Normal']))
    elements.append(Spacer(1, 10))
    
    # Données du tableau
    data = [['ID', 'Nom', 'Prénom', 'Appartement', 'Chambre', "Date d'approbation"]]
    
    for req in admis:
        data.append([
            str(req.id), req.nom, req.prenom, req.appartement or '-', req.chambre or '-',
            req.date_processed.strftime('%d/%m/%Y') if req.date_processed else '-'
        ])
    
    # Créer le tableau
    table = Table(data, repeatRows=1, colWidths=[1*cm, 3.2*cm, 3.2*cm, 5*cm, 4*cm, 3.5*cm])
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F59E0B')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 8),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('FONTSIZE', (0, 1), (-1, -1), 7),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
    ]))
    
    elements.append(table)
    doc.build(elements)
    buffer.seek(0)
    
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f'admis_logement_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf',
        mimetype='application/pdf'
    )

@app.route('/admin/export/admis_bourse/pdf')
def export_admis_bourse_pdf():
    """Exporter la liste des admis à la bourse en PDF avec signature en bas de chaque page"""
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    from reportlab.lib.pagesizes import landscape, A4
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate
    import io
    
    # Récupérer les données séparément
    etudiants = StudentRequest.query.filter_by(request_type='bourse', status='approved', categorie='etudiant').order_by(StudentRequest.nom).all()
    eleves = StudentRequest.query.filter_by(request_type='bourse', status='approved', categorie='eleve').order_by(StudentRequest.nom).all()
    
    buffer = io.BytesIO()
    
    # Template personnalisé avec signature en bas de page
    class MyDocTemplate(BaseDocTemplate):
        def __init__(self, filename, **kwargs):
            BaseDocTemplate.__init__(self, filename, **kwargs)
            
            # Définir les frames
            page_width, page_height = landscape(A4)
            margin = 1.5*cm
            footer_height = 3*cm
            
            # Frame principal (avec espace pour le pied de page)
            main_frame = Frame(
                margin, margin + footer_height,
                page_width - 2*margin, page_height - 2*margin - footer_height,
                id='main'
            )
            
            # Template avec la fonction de footer
            template = PageTemplate(
                id='with_footer',
                frames=[main_frame],
                onPage=self._footer
            )
            self.addPageTemplates([template])
        
        def _footer(self, canvas, doc):
            """Ajouter le footer (signature) sur chaque page"""
            canvas.saveState()
            
            # Position du footer
            page_width, page_height = landscape(A4)
            footer_y = 1.5*cm
            
            # Ligne de séparation
            canvas.setStrokeColor(colors.HexColor('#CCCCCC'))
            canvas.line(1.5*cm, footer_y + 2*cm, page_width - 1.5*cm, footer_y + 2*cm)
            
            # Date et signature
            canvas.setFont('Helvetica', 9)
            canvas.setFillColor(colors.black)
            
            # Date
            from datetime import datetime
            date_str = datetime.now().strftime('%d/%m/%Y')
            canvas.drawString(1.5*cm, footer_y + 1.5*cm, f"Date: {date_str}")
            
            # Signature responsable (gauche)
            canvas.drawString(1.5*cm, footer_y + 0.5*cm, "Signature du responsable")
            canvas.line(1.5*cm, footer_y + 0.3*cm, 6*cm, footer_y + 0.3*cm)
            
            # Cachet commission (droite)
            canvas.drawString(page_width - 7*cm, footer_y + 0.5*cm, "Cachet de la commission")
            canvas.line(page_width - 7*cm, footer_y + 0.3*cm, page_width - 1.5*cm, footer_y + 0.3*cm)
            
            # Numéro de page
            canvas.drawCentredString(page_width / 2, footer_y + 0.5*cm, f"Page {doc.page}")
            
            canvas.restoreState()
    
    # Créer le document avec le template personnalisé
    doc = MyDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=1*cm,
        leftMargin=1*cm,
        topMargin=1.5*cm,
        bottomMargin=1.5*cm
    )
    elements = []
    
    # Styles
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'], 
                                  fontSize=16, alignment=1, spaceAfter=10,
                                  textColor=colors.HexColor('#1E3A8A'))
    section_style = ParagraphStyle('SectionTitle', parent=styles['Heading2'], 
                                    fontSize=14, alignment=1, spaceAfter=15,
                                    textColor=colors.HexColor('#10B981'))
    subtitle_style = ParagraphStyle('Subtitle', parent=styles['Normal'], 
                                     fontSize=10, alignment=1, spaceAfter=20)
    
    date_str = datetime.now().strftime('%d/%m/%Y à %H:%M')
    
    # ==================== PAGE 1 : ÉTUDIANTS ====================
    elements.append(Paragraph("Liste des bénéficiaires - Bourse REED", title_style))
    elements.append(Paragraph(f"Généré le {date_str}", subtitle_style))
    elements.append(Spacer(1, 15))
    
    # Section Étudiants
    elements.append(Paragraph("CATÉGORIE : ÉTUDIANTS", section_style))
    elements.append(Spacer(1, 10))
    
    if not etudiants:
        elements.append(Paragraph("Aucun étudiant bénéficiaire pour la bourse.", styles['Normal']))
    else:
        # En-têtes du tableau
        data = [['N°', 'Prénom', 'Nom', 'Date naiss.', 'Lieu naiss.', 'Adresse', 'Établissement', 'Émargement']]
        
        for idx, req in enumerate(etudiants, start=1):
            date_naiss = req.date_naissance if hasattr(req, 'date_naissance') and req.date_naissance else '-'
            lieu_naiss = req.lieu_naissance if hasattr(req, 'lieu_naissance') and req.lieu_naissance else '-'
            adresse = req.adresse[:40] + '...' if len(req.adresse) > 40 else req.adresse
            
            data.append([
                str(idx), req.prenom, req.nom, date_naiss, lieu_naiss,
                adresse, req.etablissement[:30] + '...' if len(req.etablissement) > 30 else req.etablissement,
                ''
            ])
        
        col_widths = [1*cm, 2.8*cm, 2.8*cm, 2.5*cm, 3*cm, 5*cm, 4*cm, 2.5*cm]
        
        table = Table(data, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#10B981')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('VALIGN', (0, 0), (-1, 0), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('TOPPADDING', (0, 0), (-1, 0), 8),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('ALIGN', (0, 1), (0, -1), 'CENTER'),
            ('ALIGN', (7, 1), (7, -1), 'CENTER'),
            ('VALIGN', (0, 1), (-1, -1), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ('TOPPADDING', (0, 1), (-1, -1), 6),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#10B981')),
        ]))
        
        elements.append(table)
        elements.append(Spacer(1, 10))
        elements.append(Paragraph(f"Nombre total d'étudiants : {len(etudiants)}", styles['Normal']))
    
    # ==================== PAGE 2 : ÉLÈVES ====================
    if eleves:
        elements.append(PageBreak())
        
        elements.append(Paragraph("Liste des bénéficiaires - Bourse REED", title_style))
        elements.append(Paragraph(f"Généré le {date_str}", subtitle_style))
        elements.append(Spacer(1, 15))
        
        # Section Élèves
        elements.append(Paragraph("CATÉGORIE : ÉLÈVES", section_style))
        elements.append(Spacer(1, 10))
        
        data = [['N°', 'Prénom', 'Nom', 'Date naiss.', 'Lieu naiss.', 'Adresse', 'Établissement', 'Émargement']]
        
        for idx, req in enumerate(eleves, start=1):
            date_naiss = req.date_naissance if hasattr(req, 'date_naissance') and req.date_naissance else '-'
            lieu_naiss = req.lieu_naissance if hasattr(req, 'lieu_naissance') and req.lieu_naissance else '-'
            adresse = req.adresse[:40] + '...' if len(req.adresse) > 40 else req.adresse
            
            data.append([
                str(idx), req.prenom, req.nom, date_naiss, lieu_naiss,
                adresse, req.etablissement[:30] + '...' if len(req.etablissement) > 30 else req.etablissement,
                ''
            ])
        
        col_widths = [1*cm, 2.8*cm, 2.8*cm, 2.5*cm, 3*cm, 5*cm, 4*cm, 2.5*cm]
        
        table = Table(data, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F59E0B')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('VALIGN', (0, 0), (-1, 0), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('TOPPADDING', (0, 0), (-1, 0), 8),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('ALIGN', (0, 1), (0, -1), 'CENTER'),
            ('ALIGN', (7, 1), (7, -1), 'CENTER'),
            ('VALIGN', (0, 1), (-1, -1), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ('TOPPADDING', (0, 1), (-1, -1), 6),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#F59E0B')),
        ]))
        
        elements.append(table)
        elements.append(Spacer(1, 10))
        elements.append(Paragraph(f"Nombre total d'élèves : {len(eleves)}", styles['Normal']))
    
    # Construire le document
    doc.build(elements)
    buffer.seek(0)
    
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f'admis_bourse_{datetime.now().strftime("%Y%m%d_%H%M%S")}.pdf',
        mimetype='application/pdf'
    )

@app.route('/admin/debug-requests')
def debug_requests():
    if not session.get('admin_logged_in'):
        return redirect(url_for('admin_login'))
    
    from database import StudentRequest
    requests = StudentRequest.query.order_by(StudentRequest.date_submitted.desc()).limit(10).all()
    
    result = []
    for r in requests:
        result.append({
            'id': r.id,
            'nom': r.nom,
            'prenom': r.prenom,
            'categorie': r.categorie,
            'request_type': r.request_type,
            'date': str(r.date_submitted),
            'has_demande_manuscrite': bool(r.demande_manuscrite),
            'has_certificat_residence': bool(r.certificat_residence),
            'has_carte_membre_reed': bool(r.carte_membre_reed)
        })
    
    return jsonify(result)
# Gestion des erreurs
@app.errorhandler(CSRFError)
def handle_csrf_error(error):
    if request.is_json:
        return jsonify({'error': 'Jeton de securite invalide ou expire.'}), 400
    flash('Votre session de formulaire a expire. Veuillez reessayer.', 'error')
    return redirect(request.referrer or url_for('index'))

@app.errorhandler(RequestEntityTooLarge)
def handle_file_too_large(error):
    flash('Le fichier depasse la taille maximale autorisee de 50 Mo.', 'error')
    return redirect(request.referrer or url_for('index')), 413

@app.errorhandler(404)
def page_not_found(e):
    return render_template('404.html'), 404

@app.errorhandler(500)
def internal_server_error(e):
    print(f"Erreur 500: {str(e)}")
    return render_template('500.html'), 500

# Initialisation
if __name__ == '__main__':
    with app.app_context():
        try:
            db.create_all()
            # Créer le statut par défaut s'il n'existe pas
            if not ApplicationStatus.query.first():
                default_status = ApplicationStatus(logement_open=False, bourse_open=False)
                db.session.add(default_status)
                db.session.commit()
                print("✓ Statut par défaut créé (fermé)")
            print("✓ Base de données initialisée")
        except Exception as e:
            print(f"✗ Erreur initialisation DB: {str(e)}")
    
    print("\n" + "="*60)
    print("APPLICATION PRÊTE")
    print("="*60)
    print(f"Database: {app.config.get('SQLALCHEMY_DATABASE_URI', 'Non configurée')[:50]}...")
    print(f"SendGrid: {'✓ Configuré' if app.config['SENDGRID_API_KEY'] else '✗ Non configuré'}")
    print(f"Sender: {app.config['MAIL_DEFAULT_SENDER']}")
    print("="*60 + "\n")
    print(f"Upload folder: {app.config['UPLOAD_FOLDER']}")
    print(f"Upload folder exists: {os.path.exists(app.config['UPLOAD_FOLDER'])}")
    print("="*60 + "\n")
    
    app.run(debug=True, host='0.0.0.0', port=5000)
